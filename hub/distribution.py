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
import zlib
from contextlib import nullcontext, suppress
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import Any, BinaryIO
from collections.abc import Callable, Sequence

from .installer import HubError, HubInstaller
from .manifest import (
    MANIFEST_FORMAT_DECLARATIVE,
    MAX_PACKAGE_BYTES,
    PLUGIN_ID_RE,
    ManifestResourceConflictError,
    validate_manifest,
)
from .market_sources import MarketSources, OFFICIAL, RAW_CATALOG as RAW_CATALOG, Source, open_static_url
from .mirror_transport import (
    COMPAT_CATALOG_BRANCH,
    DECLARATIVE_CATALOG_BRANCH,
    TransferCancelledError,
    _call_opener,
    download_with_auto_source,
    is_official_mirror_url,
    race_verified_metadata,
)
from .security import SecurityBoundaryError, ensure_private_dir
from .signing import MAX_BUNDLE_BYTES, SignatureError, sha256_digest, validated_bundle_entries
from .updater import _open_url


CHUNK = 256 * 1024
PREVIEW_LIFETIME = 15 * 60
NETWORK_ERRORS = (OSError, http.client.HTTPException, SecurityBoundaryError)
CATALOG_ERRORS = NETWORK_ERRORS + (SignatureError, ValueError)


@dataclass
class Download:
    cancelled: threading.Event = field(default_factory=threading.Event)
    finished: threading.Event = field(default_factory=threading.Event)
    connection: socket.socket | None = None
    connections: set[socket.socket] = field(default_factory=set)

    def check(self) -> None:
        if self.cancelled.is_set():
            raise HubError("已取消安装。", code="INSTALL_CANCELLED", status_code=409)

    def register_socket(self, sock: socket.socket) -> None:
        self.connections.add(sock)
        self.connection = sock

    def unregister_socket(self, sock: socket.socket) -> None:
        self.connections.discard(sock)
        if self.connection is sock:
            self.connection = next(iter(self.connections), None)

    def abort_all(self) -> None:
        for sock in list(self.connections):
            with suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)

    def attach(self, response: http.client.HTTPResponse) -> None:
        # Retain a handle we can shut down even while urllib is blocked reading TLS.
        borrowed = socket.socket(fileno=response.fileno())
        try:
            sock = borrowed.dup()
        finally:
            borrowed.detach()
        self.register_socket(sock)


def _open_source_url(url: str, *, timeout: float = 15, allowed_proxy_prefixes: Sequence[str] = ()):
    if is_official_mirror_url(url, allowed_proxy_prefixes=allowed_proxy_prefixes):
        return _call_opener(_open_url, url, timeout=timeout, allowed_proxy_prefixes=allowed_proxy_prefixes)
    return open_static_url(url)


def _read_asset(url: str, limit: int, *, opener=_open_source_url, allowed_proxy_prefixes: Sequence[str] = ()) -> bytes:
    with _call_opener(opener, url, allowed_proxy_prefixes=allowed_proxy_prefixes) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError("Release metadata exceeds size limit")
    return data


@dataclass(frozen=True)
class PackageFiles:
    bundle: Path
    signature: Path | None
    signer_key: Path | None


@dataclass
class PackagePreview:
    owner: str
    files: PackageFiles
    plugin_id: str
    timer: threading.Timer
    unsigned_overwrite_version: str | None


def _unpack_envelope(path: Path, directory: Path) -> PackageFiles:
    limits = {"package.zip": MAX_BUNDLE_BYTES, "package.sig": 16384, "signer.pem": 16384}
    try:
        with zipfile.ZipFile(path) as envelope:
            names = sorted(envelope.namelist())
            if names not in (["package.zip"], ["package.sig", "package.zip"],
                             ["package.sig", "package.zip", "signer.pem"]):
                raise ValueError("Invalid package contents")
            for name in names:
                member = envelope.getinfo(name)
                if not 0 < member.file_size <= limits[name]:
                    raise ValueError("Invalid member size")
                with envelope.open(member) as source, (directory / name).open("xb") as output:
                    shutil.copyfileobj(source, output, CHUNK)
    except (ValueError, RuntimeError, EOFError, zipfile.BadZipFile, NotImplementedError, zlib.error) as exc:
        raise HubError("插件包格式无效，请选择有效的 .mihub 文件。",
                       code="INVALID_PLUGIN_PACKAGE", status_code=400) from exc
    path.unlink()
    return PackageFiles(directory / "package.zip", directory / "package.sig" if "package.sig" in names else None,
                        directory / "signer.pem" if "signer.pem" in names else None)


class PluginDistribution:
    def __init__(self, installer: HubInstaller, *, server: bool = False) -> None:
        self.installer = installer
        self.work = installer.hub_root / ("market-transfers" if server else "cli-transfers")
        self._refresh_lock = threading.Lock()
        self._refresh_thread: threading.Thread | None = None
        self._next_refresh = 0.0
        self.sources = MarketSources(installer, _read_asset, partial(_read_asset, opener=_open_url))
        self._icons: dict[str, tuple[str, bytes]] = {}
        self._lock = threading.Lock()
        self._previews: dict[str, PackagePreview] = {}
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

    def source_list(self) -> list[dict]:
        return [{**s.public(), "error": self.sources.snapshots.get(s.id, (0, {}, None))[2]}
                for s in self.sources.list()]

    def inspect_source(self, url: str) -> dict:
        return self.sources.inspect(url).public()

    def add_source(self, url: str, fingerprint: str) -> str:
        return self.sources.inspect(url, fingerprint).id

    def change_source(self, source_id: str, action: str) -> None:
        with self.sources.mutation_lock, self.sources.state_lock:
            sources = self.sources.list()
            source = next((s for s in sources if s.id == source_id), None)
            if not source:
                raise HubError("找不到此软件源。", code="SOURCE_NOT_FOUND", status_code=404)
            if source.id == OFFICIAL and action != "refresh":
                raise HubError("内置第一方源始终启用。", code="SOURCE_BUILTIN", status_code=409)
            if action == "remove":
                self.sources.save([s for s in sources if s.id != source_id])
                self.sources.snapshots.pop(source_id, None)
                self._icons.clear()  # Entries are keyed by plugin ID, not source ID.
                (self.sources.directory / (source_id + ".json")).unlink(missing_ok=True)
            elif action in ("enable", "disable"):
                enabled = action == "enable"
                if source.enabled == enabled:
                    return
                with self.sources.developer_mode.source_change() if enabled else nullcontext():
                    self.sources.save([replace(s, enabled=enabled) if s.id == source_id else s for s in sources])
            elif action != "refresh":
                raise HubError("无效的软件源操作。", code="INVALID_SOURCE_ACTION", status_code=400)
        if action == "refresh" and source.enabled:
            self.sources.snapshot(source, force=True)

    def refresh_source_by_id(self, source_id: str, *, force: bool = True) -> tuple[dict[str, Any], str | None]:
        source = next((s for s in self.sources.list() if s.id == source_id), None)
        if source is None or not source.enabled:
            raise HubError("绑定的软件源已停用或移除。", code="SOURCE_UNAVAILABLE", status_code=409)
        return self.sources.snapshot(source, force=force)

    def refresh_all_enabled_sources(
        self,
        *,
        force: bool = True,
        skip_source_ids: set[str] | frozenset[str] = frozenset(),
    ) -> dict[str, str | None]:
        results: dict[str, str | None] = {}
        for source in self.sources.list():
            if not source.enabled or source.id in skip_source_ids:
                continue
            _doc, err = self.sources.snapshot(source, force=force)
            results[source.id] = err
        return results

    def last_source_check_at(self) -> int | None:
        enabled_ids = {s.id for s in self.sources.list() if s.enabled}
        with self.sources.state_lock:
            stamps = [
                int(ts)
                for sid, ts in self.sources.last_checked_at.items()
                if sid in enabled_ids and isinstance(ts, (int, float)) and ts > 0
            ]
        return max(stamps) if stamps else None

    def is_refreshing(self) -> bool:
        with self._refresh_lock:
            return self._refresh_thread is not None and self._refresh_thread.is_alive()

    def _start_catalog_refresh(self, sources: list[Source]) -> bool:
        with self._refresh_lock:
            if self._refresh_thread is not None and self._refresh_thread.is_alive():
                return True
            stale = [source for source in sources if self.sources.needs_refresh(source)]
            if not stale or time.monotonic() < self._next_refresh:
                return False

            def refresh() -> None:
                try:
                    for source in stale:
                        self.sources.snapshot(source)
                finally:
                    # Give waiting clients a completed view even when a slow sweep outlasts a source's retry TTL.
                    with self._refresh_lock:
                        self._next_refresh = time.monotonic() + 30

            self._refresh_thread = threading.Thread(target=refresh, name="market-catalog-refresh", daemon=True)
            self._refresh_thread.start()
            return True

    def catalog(self, *, cached: bool = False) -> tuple[dict[str, Any], str | None]:
        sources = [source for source in self.sources.list() if source.enabled]
        refreshing = cached and self._start_catalog_refresh(sources)
        offered: dict[str, list[dict]] = {}
        catalog = {"schemaVersion": 1}
        errors = []
        for source in sources:
            snapshot, error = self.sources.cached_snapshot(source) if cached else self.sources.snapshot(source)
            if source.id == OFFICIAL:
                catalog = dict(snapshot)
            if error:
                errors.append(f"{source.name}：{error}")
            for pkg in snapshot["packages"]:
                # Only copy signed distribution metadata. Installation state and source attribution belong to the Hub.
                fields = ("id", "name", "version", "summary", "category", "categoryLabel", "port", "pluginId", "uiKey",
                          "channel", "navigation", "bundle", "signature", "sha256", "releaseTag", "assetSize",
                          "assetName", "iconSha256", "firstPartySocketBridge", "entry", "extension",
                          "dataVersion", "minDataVersion", "autoUpdate", "suppressUpdate", "manifestFormat")
                entry = {field: pkg[field] for field in fields if field in pkg}
                entry.update(sourceId=source.id, sourceName=source.name, sourceFingerprint=source.fingerprint,
                             icon=f"icons/{pkg['id']}.png")
                offered.setdefault(pkg["id"], []).append(entry)
        selected = []
        for plugin_id, choices in offered.items():
            entry = choices[0]
            if len(choices) > 1:
                state_file = self.installer.state_dir / (plugin_id + ".json")
                try:
                    bound = self.installer.installed_source(self.installer._read_state_file(state_file)) if state_file.exists() or state_file.is_symlink() else None
                except (ValueError, TypeError, OSError, SecurityBoundaryError):
                    entry["sourceIssue"] = "无法读取插件安装来源，请修复该插件状态后重试。"
                    selected.append(entry)
                    continue
                matching = next((p for p in choices if p["sourceId"] == bound), None)
                if matching:
                    entry = matching
                else:
                    names = "、".join(f"{p['sourceName']} ({p['sourceId'][:8]})" for p in choices)
                    entry["sourceIssue"] = "插件 ID 冲突，请停用冲突来源后再安装：" + names
            selected.append(entry)
        if cached:
            catalog["sourcesRefreshing"] = refreshing
        return {**catalog, "packages": selected}, " ".join(errors) or None

    def icon(self, filename: str) -> bytes | None:
        plugin_id = filename.removesuffix(".png")
        if filename != plugin_id + ".png" or not PLUGIN_ID_RE.fullmatch(plugin_id):
            return None
        catalog, _ = self.catalog(cached=True)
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
                source = next((s for s in self.sources.list() if s.id == pkg["sourceId"] and s.enabled), None)
                if source is None:
                    return None
                if source.id == OFFICIAL:
                    mirrors = self.sources.official_github_mirrors(catalog)

                    def fetch_verified_icon(_label: str, url: str) -> bytes:
                        candidate = _read_asset(url, 2 * 1024 * 1024, allowed_proxy_prefixes=mirrors)
                        if hashlib.sha256(candidate).hexdigest() != digest:
                            raise ValueError("Icon digest mismatch")
                        return candidate

                    icon_branch = (
                        DECLARATIVE_CATALOG_BRANCH
                        if catalog.get("manifestFormat") == MANIFEST_FORMAT_DECLARATIVE
                        else COMPAT_CATALOG_BRANCH
                    )
                    _, raced, _ = race_verified_metadata(
                        source.icon_urls(filename, github_mirrors=mirrors, catalog_branch=icon_branch),
                        fetch_verified_icon,
                        freshness_key=lambda _payload: 0,
                    )
                    if raced is not None:
                        data = raced
                else:
                    data = _read_asset(f"{source.base}/icons/{filename}", 2 * 1024 * 1024)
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
            transfer.abort_all()
        # The worker closes its files and removes the temporary directory before acknowledging.
        transfer.finished.wait()

    def install_online(self, package_id: str, *, source_id: str = OFFICIAL, clean_mode: str = "none", operation_id: str = "",
                       progress: Callable[..., None] | None = None) -> dict[str, Any]:
        transfer = Download()
        try:
            catalog, _ = self.catalog()
            pkg = next((p for p in catalog["packages"] if p["id"] == package_id), None)
            if not pkg:
                raise HubError("在线清单中没有此插件。", code="PLUGIN_NOT_FOUND", status_code=404)
            if pkg.get("suppressUpdate") is True:
                raise HubError("该插件版本已暂停在线推送，请从 Release 手动下载安装包。",
                               code="PLUGIN_UPDATE_SUPPRESSED", status_code=409)
            origin = next((s for s in self.sources.list() if s.id == source_id and s.enabled), None)
            if origin is None or pkg["sourceId"] != source_id or pkg.get("sourceIssue"):
                raise HubError(pkg.get("sourceIssue") or "软件源或安装来源已更改，请刷新后重试。",
                               code="PLUGIN_SOURCE_MISMATCH", status_code=409)
            tag, name, size = pkg.get("releaseTag"), pkg.get("assetName"), pkg.get("assetSize")
            # load_verified_catalog already validates the Release tag and exact asset name.
            if not tag or not name or not size:
                raise HubError("此版本缺少可用的 Release 安装包。", code="PLUGIN_RELEASE_UNAVAILABLE", status_code=502)
            with self._temp() as tmp:
                directory = Path(tmp)
                path = directory / "release.mihub"
                verified_files: list[PackageFiles] = []
                key = self.installer.public_key
                if origin.id != OFFICIAL:
                    key = directory / "source-public.pem"
                    key.write_text(origin.pem, encoding="ascii")

                def register_sock(sock: socket.socket) -> None:
                    with self._lock:
                        transfer.register_socket(sock)
                        if transfer.cancelled.is_set():
                            with suppress(OSError):
                                sock.shutdown(socket.SHUT_RDWR)

                def unregister_sock(sock: socket.socket) -> None:
                    with self._lock:
                        transfer.unregister_socket(sock)

                def handle_stage(kind: str, detail: str) -> None:
                    if not progress:
                        return
                    if kind == "downloading":
                        detail = detail.replace("下载…", "下载安装包")
                    with self._lock:
                        if transfer.cancelled.is_set():
                            return
                        progress(operation_id, stage="downloading", progress_mode="determinate", detail=detail)

                def handle_progress(downloaded: int, expected: int) -> None:
                    if not progress or expected <= 0:
                        return
                    with self._lock:
                        if transfer.cancelled.is_set():
                            return
                        progress(operation_id, percent=100 * downloaded / expected)

                def verify_package(asset_path: Path, _label: str, _url: str) -> None:
                    stage_dir = directory / f"unpack-{secrets.token_hex(4)}"
                    stage_dir.mkdir()
                    try:
                        unpacked = _unpack_envelope(asset_path, stage_dir)
                        if sha256_digest(unpacked.bundle) != pkg["sha256"]:
                            raise ValueError("安装包内部摘要与已签名清单不符。")
                        # A mirror is accepted only after all signed members
                        # pass verification. The final installation verifies again.
                        self.installer.verify_package_signer(
                            unpacked.bundle, unpacked.signature, unpacked.signer_key,
                            developer_mode=False, trusted_source_key=key,
                        )
                        verified_files.append(unpacked)
                    except Exception:
                        shutil.rmtree(stage_dir, ignore_errors=True)
                        raise

                with self._lock:
                    if operation_id:
                        self._downloads[operation_id] = transfer
                    if progress:
                        progress(operation_id, stage="downloading", progress_mode="determinate", percent=0,
                                 detail="正在准备下载安装包")
                if origin.id == OFFICIAL:
                    mirrors = self.sources.official_github_mirrors(catalog)
                    candidates = origin.asset_urls(pkg, github_mirrors=mirrors)
                    source_opener = partial(_open_source_url, allowed_proxy_prefixes=mirrors)
                else:
                    candidates = origin.asset_urls(pkg)
                    source_opener = _open_source_url

                try:
                    download_with_auto_source(
                        candidates,
                        path,
                        expected_size=size,
                        opener=source_opener,
                        magic_prefix=b"PK\x03\x04",
                        cancel_event=transfer.cancelled,
                        register_socket=register_sock if operation_id else None,
                        unregister_socket=unregister_sock if operation_id else None,
                        on_stage=handle_stage,
                        on_progress=handle_progress,
                        verify_file=verify_package,
                        recoverable_errors=(*NETWORK_ERRORS, ValueError, SignatureError, HubError),
                    )
                except TransferCancelledError as exc:
                    raise HubError("已取消安装。", code="INSTALL_CANCELLED", status_code=409) from exc
                except (*NETWORK_ERRORS, ValueError, SignatureError) as exc:
                    transfer.check()
                    raise HubError("无法下载插件包，请检查 NAS 网络后重试。",
                                   code="PLUGIN_DOWNLOAD_FAILED", status_code=502) from exc

                # Cancellation and the handoff to the installer have one linearization point.
                with self._lock:
                    transfer.check()
                    self._downloads.pop(operation_id, None)
                    if progress:
                        progress(operation_id, stage="installing", progress_mode="indeterminate",
                                 detail="正在校验签名并安装插件")
                try:
                    files = verified_files[-1]
                    with self.sources.mutation_lock:
                        with self.sources.state_lock:
                            current = origin in self.sources.list()
                        if not current:
                            raise HubError("下载期间软件源已停用或移除。", code="SOURCE_CHANGED", status_code=409)
                        return self.installer.install_artifact(
                            files.bundle, files.signature, signer_key=files.signer_key, trusted_source_key=key,
                            source_id=origin.id, source_name=origin.name, package_id=package_id, clean_mode=clean_mode,
                            expected_sha256=pkg["sha256"], expected_version=pkg["version"], channel="online",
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
                for sock in list(transfer.connections):
                    with suppress(OSError):
                        sock.close()
                transfer.connections.clear()
                transfer.connection = None
                transfer.finished.set()

    def preview(self, stream: BinaryIO, length: int, owner: str, *, developer_mode: bool = False) -> dict[str, Any]:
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
            files = _unpack_envelope(path, directory)
            signature_status, fingerprint = self.installer.verify_package_signer(
                files.bundle, files.signature, files.signer_key, developer_mode=developer_mode,
            )
            try:
                with zipfile.ZipFile(files.bundle) as package:
                    validated_bundle_entries(package)
                    if (package.getinfo("manifest.json").file_size > 1024 * 1024
                            or package.getinfo("icon").file_size > 2 * 1024 * 1024):
                        raise ValueError("Preview metadata exceeds size limit")
                    manifest = validate_manifest(json.loads(package.read("manifest.json")), for_install=True)
                    icon = base64.b64encode(package.read("icon")).decode("ascii")
                    description = manifest.get("summary") or manifest["registry"].get("frontend", {}).get("desc", "")
                    if not isinstance(description, str):
                        raise ValueError("Invalid plugin description")
            except ManifestResourceConflictError as exc:
                raise HubError(str(exc), code="PLUGIN_RESOURCE_CONFLICT", status_code=409) from exc
            except (KeyError, ValueError, zipfile.BadZipFile, RuntimeError, EOFError) as exc:
                raise HubError("插件包内容校验失败，请检查清单和图标。",
                               code="INVALID_PLUGIN_PACKAGE", status_code=400) from exc
            pid, version = manifest["id"], manifest["version"]
            state, compatibility = self.installer.evaluate_install_compatibility(
                manifest, fingerprint, channel="manual"
            )
            installed_status = self.installer.installed_signer(state)[0] if state else None
            installed_version = state["manifest"]["version"] if state else None
            token = secrets.token_urlsafe(24)
            timer = threading.Timer(PREVIEW_LIFETIME, self.discard, args=(token, owner))
            timer.daemon = True
            with self._lock:
                self._previews[token] = PackagePreview(
                    owner, files, pid, timer, installed_version if signature_status == installed_status == "unsigned" else None,
                )
                timer.start()
            return {"token": token, "id": pid, "name": manifest["name"], "version": version,
                    "dataVersion": manifest.get("dataVersion"),
                    "minDataVersion": manifest.get("minDataVersion"),
                    "compatibility": compatibility,
                    "extension": manifest.get("extension"),
                    "installedVersion": installed_version,
                    "signatureStatus": signature_status, "signerFingerprint": fingerprint,
                    "installedSignatureStatus": installed_status,
                    "iconUrl": "data:image/png;base64," + icon,
                    "description": description}
        except OSError as exc:
            shutil.rmtree(directory)
            raise HubError("未能保存上传的插件包，请检查可用空间并重试。",
                           code="PLUGIN_UPLOAD_FAILED", status_code=400) from exc
        except BaseException:
            shutil.rmtree(directory)
            raise

    def _preview_record(self, token: str, owner: str, *, take: bool = False) -> PackagePreview:
        with self._lock:
            record = self._previews.get(token)
            if not record or record.owner != owner:
                raise HubError("安装预览已过期，请重新选择插件包。", code="PREVIEW_EXPIRED", status_code=404)
            if take:
                del self._previews[token]
                record.timer.cancel()
            return record

    def preview_id(self, token: str, owner: str) -> str:
        return self._preview_record(token, owner).plugin_id

    def discard(self, token: str, owner: str) -> None:
        try:
            record = self._preview_record(token, owner, take=True)
        except HubError:
            return
        shutil.rmtree(record.files.bundle.parent)

    def install_preview(self, token: str, owner: str, *, developer_mode: bool = False,
                        confirm_unsigned_overwrite: bool = False, clean_mode: str = "none",
                        force_data_incompatible: bool = False) -> dict[str, Any]:
        record = self._preview_record(token, owner, take=True)
        files = record.files
        try:
            return self.installer.install_artifact(
                files.bundle, files.signature, signer_key=files.signer_key,
                package_id=record.plugin_id, clean_mode=clean_mode, developer_mode=developer_mode,
                confirmed_unsigned_version=record.unsigned_overwrite_version if confirm_unsigned_overwrite else None,
                channel="manual", force_data_incompatible=force_data_incompatible,
            )
        finally:
            shutil.rmtree(files.bundle.parent)

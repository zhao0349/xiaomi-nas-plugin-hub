"""Owner-initiated upgrades from the project's signed stable release manifest."""

from __future__ import annotations

import hashlib
import http.client
import json
import logging
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Sequence
from urllib.parse import urlsplit

from . import log_utils, native_entry, stable_release
from .deploy import HUB_BASE_POSIX, TRUSTED_PUBLIC_KEY_POSIX, DeployError, _verify_anchor_permissions
from .market_sources import load_verified_official_github_mirrors
from .mirror_transport import (
    CNB_RAW_STABLE,
    CNB_REPOSITORY_URL,
    DEFAULT_GITHUB_MIRROR_PREFIXES,
    GITHUB_RAW_STABLE,
    GITHUB_REPOSITORY_URL,
    MIRROR_LABELS,
    ReleaseRedirectHandler,
    _call_opener,
    apply_github_mirror_prefix,
    cnb_release_asset_url,
    download_with_auto_source,
    github_release_asset_url,
    mirror_proxy_label,
    open_release_url,
    race_verified_metadata,
    validate_github_mirrors,
)
from .security import SecurityBoundaryError, atomic_write_private_json, ensure_private_dir, read_private_json
from .signing import SignatureError, require_p256_public_key, sha256_digest, validate_rel_posix_path, verify_detached
from .version import HUB_VERSION, parse_version

REPOSITORY_URL = GITHUB_REPOSITORY_URL
CNB_URL = CNB_REPOSITORY_URL
STABLE_CHANNELS = {
    CNB_URL: CNB_RAW_STABLE,
    REPOSITORY_URL: GITHUB_RAW_STABLE,
}
ARCHIVE_NAME = stable_release.ARCHIVE_NAME
SIGNATURE_NAME = ARCHIVE_NAME + ".sig"
UPDATE_UNIT = "xiaomi-plugin-hub-update.service"


class HubUpdateError(SecurityBoundaryError):
    """Error suitable for the authenticated update API."""


class _ChannelNotFound(Exception):
    """Internal sentinel for 404 responses prior to downloading a stable manifest."""


class _ReleaseRedirect(ReleaseRedirectHandler):
    def __init__(
        self,
        *,
        allowed_proxy_prefixes: Sequence[str] = (),
        max_redirections: int = 5,
        check_public_ip: bool = True,
    ) -> None:
        super().__init__(
            error_factory=lambda message: HubUpdateError("UPDATE_REDIRECT_DENIED", message, 502),
            allowed_proxy_prefixes=allowed_proxy_prefixes,
            max_redirections=max_redirections,
            check_public_ip=check_public_ip,
        )


def _open_url(
    url: str,
    *,
    timeout: float = 15,
    allowed_proxy_prefixes: Sequence[str] | None = None,
):
    return open_release_url(
        url,
        timeout=timeout,
        redirect_handler=_ReleaseRedirect(allowed_proxy_prefixes=allowed_proxy_prefixes or ()),
        allowed_proxy_prefixes=allowed_proxy_prefixes,
    )


def _asset_url(tag: str, name: str, repository: str = REPOSITORY_URL) -> str:
    if repository == CNB_URL:
        return cnb_release_asset_url(tag, name)
    if repository == REPOSITORY_URL:
        return github_release_asset_url(tag, name)
    return apply_github_mirror_prefix(repository, github_release_asset_url(tag, name))


def _github_mirrors_for_root(root: Path | None, anchor: Path) -> list[str]:
    if root is None:
        return list(DEFAULT_GITHUB_MIRROR_PREFIXES)
    hub_root = root / HUB_BASE_POSIX.lstrip("/")
    return load_verified_official_github_mirrors(hub_root, hub_root / "catalog", anchor)


def _trust_anchor(root: Path) -> Path:
    anchor = root / TRUSTED_PUBLIC_KEY_POSIX.lstrip("/")
    try:
        _verify_anchor_permissions(anchor, isolated_root=root != Path("/"))
        require_p256_public_key(anchor)
    except (DeployError, OSError, SignatureError) as exc:
        raise HubUpdateError("UPDATE_TRUST_ANCHOR_INVALID", "设备缺少可用的已固定发行公钥。", 409) from exc
    return anchor


def _stable_release(
    anchor: Path,
    *,
    root: Path | None = None,
    github_mirrors: Sequence[str] | None = None,
) -> tuple[dict, str, str] | None:
    mirrors = (
        _github_mirrors_for_root(root, anchor)
        if github_mirrors is None
        else validate_github_mirrors(github_mirrors)
    )
    channel_candidates = [
        (CNB_URL, CNB_RAW_STABLE),
        *((prefix, apply_github_mirror_prefix(prefix, GITHUB_RAW_STABLE)) for prefix in mirrors),
        (REPOSITORY_URL, GITHUB_RAW_STABLE),
    ]

    def fetch_channel(_repo: str, base: str) -> tuple[dict, str]:
        with tempfile.TemporaryDirectory(prefix="xmhub-stable-") as temp:
            manifest = Path(temp) / stable_release.MANIFEST_NAME
            signature = Path(temp) / stable_release.SIGNATURE_NAME
            try:
                _, digest = _download(
                    f"{base}/{manifest.name}",
                    manifest,
                    16 * 1024,
                    allowed_proxy_prefixes=mirrors,
                )
                _download(
                    f"{base}/{signature.name}",
                    signature,
                    4096,
                    allowed_proxy_prefixes=mirrors,
                )
                verify_detached(manifest, signature, anchor)
                return stable_release.parse_stable_release(manifest.read_bytes()), digest
            except urllib.error.HTTPError as exc:
                exc.close()
                if exc.code == 404 and not manifest.exists():
                    raise _ChannelNotFound() from exc
                raise

    repository, result, errors = race_verified_metadata(
        channel_candidates,
        fetch_channel,
        freshness_key=lambda item: (
            parse_version(item[0]["version"]),
            1 if stable_release.is_update_suppressed(item[0]) else 0,
            0 if stable_release.is_auto_update_allowed(item[0]) else 1,
        ),
    )
    if result is not None and repository is not None:
        manifest, digest = result
        return manifest, repository, digest
    if len(errors) == len(channel_candidates) and all(isinstance(err, _ChannelNotFound) for err in errors.values()):
        return None
    raise HubUpdateError("UPDATE_RELEASE_UNAVAILABLE", "无法从 CNB、GitHub 加速源或 GitHub 获取并验证 Hub 稳定版清单，请稍后重试。", 502)


def _download(
    url: str,
    destination: Path,
    limit: int,
    *,
    allowed_proxy_prefixes: Sequence[str] | None = None,
) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    with _call_opener(_open_url, url, timeout=15, allowed_proxy_prefixes=allowed_proxy_prefixes) as source, destination.open("xb") as output:
        while chunk := source.read(1024 * 1024):
            size += len(chunk)
            if size > limit:
                raise HubUpdateError("UPDATE_ASSET_TOO_LARGE", "发行附件超过允许大小。", 502)
            output.write(chunk)
            digest.update(chunk)
    return size, digest.hexdigest()


def _verified_archive(
    release: dict,
    preferred: str,
    anchor: Path,
    work: Path,
    *,
    on_status: Callable[[str], None] | None = None,
    github_mirrors: Sequence[str] | None = None,
) -> Path:
    archive, signature = work / ARCHIVE_NAME, work / SIGNATURE_NAME
    tag = release["releaseTag"]
    mirrors = (
        list(DEFAULT_GITHUB_MIRROR_PREFIXES)
        if github_mirrors is None
        else validate_github_mirrors(github_mirrors)
    )
    ordered_repos = [CNB_URL, *mirrors, REPOSITORY_URL]
    if preferred in ordered_repos:
        ordered_repos = [preferred, *(repo for repo in ordered_repos if repo != preferred)]
    candidates = [
        (MIRROR_LABELS.get(repo) or mirror_proxy_label(repo), _asset_url(tag, ARCHIVE_NAME, repo))
        for repo in ordered_repos
    ]
    sig_url_by_archive = {
        archive_url: _asset_url(tag, SIGNATURE_NAME, repo)
        for repo, (_, archive_url) in zip(ordered_repos, candidates)
    }
    all_sig_urls = [_asset_url(tag, SIGNATURE_NAME, repo) for repo in ordered_repos]

    def handle_stage(kind: str, detail: str) -> None:
        if on_status is None:
            return
        if kind == "probing":
            on_status(detail.replace("下载源", "Hub 更新源"))
        elif kind == "downloading":
            on_status(detail.replace("下载…", "下载 Hub 更新包…"))
        else:
            on_status(detail)

    def verify_archive(archive_path: Path, _label: str, url: str) -> None:
        if archive_path.stat().st_size != release["assetSize"] or sha256_digest(archive_path) != release["sha256"]:
            raise HubUpdateError("UPDATE_ARCHIVE_MISMATCH", "安装包与已验签清单中的长度或摘要不符。", 409)
        primary_sig = sig_url_by_archive[url]
        sig_candidates = [primary_sig, *(cand for cand in all_sig_urls if cand != primary_sig)]
        last_sig_error: SignatureError | None = None
        last_net_error: Exception | None = None
        for sig_url in sig_candidates:
            signature.unlink(missing_ok=True)
            try:
                _download(sig_url, signature, 4096, allowed_proxy_prefixes=mirrors)
                verify_detached(archive_path, signature, anchor)
                return
            except SignatureError as exc:
                last_sig_error = exc
            except (OSError, http.client.HTTPException, SecurityBoundaryError) as exc:
                if isinstance(exc, urllib.error.HTTPError):
                    exc.close()
                last_net_error = exc
        if last_sig_error is not None:
            raise HubUpdateError("UPDATE_SIGNATURE_INVALID", "设备已固定的发行公钥未能验证安装包签名。", 409) from last_sig_error
        if last_net_error is not None:
            raise last_net_error
        raise HubUpdateError("UPDATE_SIGNATURE_INVALID", "无法下载或验证安装包签名。", 502)

    magic_prefix = b"\x1f\x8b" if release["assetSize"] >= 64 else b""
    try:
        download_with_auto_source(
            candidates,
            archive,
            expected_size=release["assetSize"],
            opener=lambda u, timeout=15: _call_opener(_open_url, u, timeout=timeout, allowed_proxy_prefixes=mirrors),
            magic_prefix=magic_prefix,
            on_stage=handle_stage,
            verify_file=verify_archive,
        )
        return archive
    except HubUpdateError as exc:
        log_utils.log_event(
            log_utils.get_service_logger("hub-update", default_log_dir=native_entry.hub_log_dir(),
                                         settings_path=native_entry.hub_log_settings_path()),
            logging.WARNING,
            "hub_update_download_or_verify_failed",
            error_code=exc.code,
            error=exc.message,
        )
        raise
    except (OSError, http.client.HTTPException, ValueError, SignatureError) as exc:
        log_utils.log_event(
            log_utils.get_service_logger("hub-update", default_log_dir=native_entry.hub_log_dir(),
                                         settings_path=native_entry.hub_log_settings_path()),
            logging.ERROR,
            "hub_update_assets_unavailable",
            exc_type=type(exc).__name__,
            error=str(exc),
        )
        raise HubUpdateError("UPDATE_ASSETS_UNAVAILABLE", "无法从 CNB、GitHub 加速源或 GitHub 下载已验签清单指定的 Hub 安装包与签名。", 502) from exc


def _unpack(archive: Path, destination: Path) -> None:
    remaining = shutil.disk_usage(destination).free
    with tarfile.open(archive, "r|gz") as package:
        for entry in package:
            target = destination / validate_rel_posix_path(entry.name)
            if entry.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif entry.isfile():
                if entry.size > remaining:
                    raise HubUpdateError("UPDATE_INSUFFICIENT_SPACE", "设备空间不足，无法解开 Hub 更新安装包。", 409)
                remaining -= entry.size
                target.parent.mkdir(parents=True, exist_ok=True)
                with package.extractfile(entry) as source, target.open("xb") as output:
                    shutil.copyfileobj(source, output)
                target.chmod(0o755 if entry.mode & 0o111 else 0o644)
            else:
                raise ValueError("unexpected bootstrap archive entry")


def _apply_release(
    root: Path,
    user_id: str,
    version: str,
    checked_digest: str | None,
    work: Path,
    *,
    trigger: str = "manual",
    on_status: Callable[[str], None] | None = None,
) -> None:
    anchor = _trust_anchor(root)
    mirrors = _github_mirrors_for_root(root, anchor)
    release = _stable_release(anchor, root=root, github_mirrors=mirrors)
    if not release:
        raise HubUpdateError("UPDATE_RELEASE_CHANGED", "可安装版本已改变，请重新检查更新。", 409)
    manifest, repository, digest = release
    if stable_release.is_update_suppressed(manifest):
        raise HubUpdateError("UPDATE_SUPPRESSED", "该 Hub 版本已暂停在线推送，请从 GitHub Release 手动下载。", 409)
    if trigger == "auto" and not stable_release.is_auto_update_allowed(manifest):
        raise HubUpdateError("AUTO_UPDATE_DISABLED", "该 Hub 版本已关闭自动更新，请手动检查更新。", 409)
    if (manifest["version"] != version or parse_version(version) <= parse_version(HUB_VERSION)
            or checked_digest is not None and checked_digest != digest):
        raise HubUpdateError("UPDATE_RELEASE_CHANGED", "Hub 稳定版清单已改变，请重新检查更新。", 409)
    if shutil.disk_usage(work).free < manifest["assetSize"]:
        raise HubUpdateError("UPDATE_INSUFFICIENT_SPACE", "设备空间不足，无法下载安装包。", 409)
    archive = _verified_archive(manifest, repository, anchor, work, on_status=on_status, github_mirrors=mirrors)
    if on_status is not None:
        on_status("正在校验签名并安装 Hub 更新…")
    release_dir = work / "release"
    release_dir.mkdir()
    _unpack(archive, release_dir)
    marker = release_dir / "hub" / "VERSION"
    if not marker.is_file() or marker.read_text(encoding="ascii").strip() != version:
        raise HubUpdateError("UPDATE_VERSION_MISMATCH", "签名安装包的 Hub 版本与发行版本不符。", 409)
    installed_marker = root / HUB_BASE_POSIX.lstrip("/") / "current" / "hub" / "VERSION"
    installed_version = installed_marker.read_text(encoding="ascii").strip()
    if parse_version(version) <= parse_version(installed_version):
        raise HubUpdateError("UPDATE_RELEASE_CHANGED", "设备上的 Hub 版本已改变，请重新检查更新。", 409)
    cmd = [
        "/bin/sh", str(release_dir / "scripts" / "deploy.sh"), "upgrade",
        "--user-id", user_id, "--catalog", str(release_dir / "catalog"), "--json",
    ]
    if root != Path("/"):
        cmd.extend(("--root", str(root)))
    proc = subprocess.run(cmd, cwd=release_dir, capture_output=True, text=True, check=False)
    if proc.returncode:
        update_logger = log_utils.get_service_logger(
            "hub-update",
            root=root,
            default_log_dir=native_entry.hub_log_dir(root),
            settings_path=native_entry.hub_log_settings_path(root),
        )
        try:
            failure = json.loads(proc.stdout)
            reason = failure["errorCode"]
            log_utils.log_event(
                update_logger,
                logging.ERROR,
                "hub_update_deploy_failed",
                version=version,
                error_code=reason,
                error=failure["error"],
                persist=True,
            )
        except (ValueError, KeyError, TypeError):
            log_utils.log_event(
                update_logger,
                logging.ERROR,
                "hub_update_deploy_failed",
                version=version,
                rc=proc.returncode,
                stderr=proc.stderr[-512:] if proc.stderr else "",
                persist=True,
            )
            reason = "DEPLOY_FAILED"
        raise HubUpdateError("UPDATE_DEPLOY_FAILED", f"Hub 升级失败（{reason}），请查看更新服务日志。", 500)


class HubUpdater:
    def __init__(self, installer):
        self.installer = installer
        self._lock = threading.RLock()
        self._cache_lock = threading.RLock()
        self._cached_release: dict | None = None
        self._cache_expires_mono: float = 0.0
        self._last_checked_at: int | None = None
        self._last_check_error: str | None = None
        self._bg_refresh_thread: threading.Thread | None = None
        self._bg_refreshing: bool = False
        self._wall_clock: Callable[[], float] = time.time
        self._monotonic_clock: Callable[[], float] = time.monotonic

    @property
    def _state_file(self) -> Path:
        return self.installer.hub_root / "update" / "status.json"

    def _update_unit_active(self) -> bool:
        if self.installer.root != Path("/") or not self.installer.execute_system:
            return False
        result = subprocess.run(
            ["/usr/bin/systemctl", "show", UPDATE_UNIT, "--property=ActiveState"],
            capture_output=True, text=True, timeout=5, check=True,
        )
        return result.stdout.strip().removeprefix("ActiveState=") in {"activating", "active", "reloading", "deactivating"}

    def _start_update_service(self) -> None:
        if self.installer.root != Path("/") or not self.installer.execute_system:
            raise HubUpdateError("UPDATE_SERVICE_UNAVAILABLE", "当前环境未启用 NAS 系统更新服务。", 503)
        subprocess.run(
            ["/usr/bin/systemctl", "restart", UPDATE_UNIT], capture_output=True, timeout=15, check=True,
        )

    def _read_status(self) -> dict:
        try:
            state = read_private_json(self._state_file, default={"status": "idle"})
        except SecurityBoundaryError as exc:
            if exc.code != "CORRUPTED_STATE_JSON":
                raise
            state = None
        if not isinstance(state, dict) or state.get("status") not in (
            "idle", "no_release", "available", "up_to_date", "installing", "succeeded", "failed",
        ):
            try:
                if self._update_unit_active():
                    return {"status": "installing", "message": "更新服务正在执行，暂时无法读取进度。"}
            except (OSError, subprocess.SubprocessError) as exc:
                raise HubUpdateError("UPDATE_SERVICE_UNAVAILABLE", "未能查询系统更新服务状态。", 503) from exc
            if state == {}:  # Historical empty placeholder, not a malformed progress record.
                return {"status": "idle"}
            return {"status": "failed", "message": "上次 Hub 更新状态损坏，请重新检查更新。"}
        return state

    def _saved_status(self) -> dict:
        state = self._read_status()
        if not isinstance(state, dict) or not isinstance(state.get("status"), str):
            state = {"status": "idle"}
        if state.get("status") == "installing":
            try:
                active = self._update_unit_active()
            except (OSError, subprocess.SubprocessError) as exc:
                raise HubUpdateError("UPDATE_SERVICE_UNAVAILABLE", "未能查询系统更新服务状态。", 503) from exc
            if not active:
                # The worker may have published its result just before systemd exited.
                state = self._read_status()
                if state.get("status") == "installing":
                    state.update(status="failed", message="上次 Hub 更新已中断，请重新检查更新。")
                    atomic_write_private_json(self._state_file, state)
        if state.get("status") == "available":
            latest = state.get("latestVersion")
            if not state.get("manifestSha256") or not isinstance(latest, str):
                return {"status": "idle"}  # Cached by a version predating signed release pointers.
            try:
                if parse_version(latest) <= parse_version(HUB_VERSION):
                    return {"status": "up_to_date", "latestVersion": latest}
            except ValueError:
                return {"status": "idle"}
        return state

    @staticmethod
    def _public_status(state: dict) -> dict:
        return {
            "currentVersion": HUB_VERSION,
            **{k: v for k, v in state.items() if k not in ("manifestSha256", "trigger")},
        }

    def status(self) -> dict:
        with self._lock:
            return self._public_status(self._saved_status())

    def _record_release_cache(
        self,
        release: tuple[dict, str, str] | None,
        *,
        error: str | None = None,
        ttl_sec: float | None = None,
    ) -> dict:
        now_wall = int(self._wall_clock())
        now_mono = float(self._monotonic_clock())
        effective_ttl = (30.0 if error else 120.0) if ttl_sec is None else max(0.0, float(ttl_sec))
        with self._cache_lock:
            self._last_checked_at = now_wall
            self._cache_expires_mono = now_mono + effective_ttl
            if error is not None:
                self._last_check_error = error
                if self._cached_release is None:
                    self._cached_release = {
                        "status": "failed",
                        "latestVersion": None,
                        "manifestSha256": None,
                        "suppressed": False,
                        "autoUpdateAllowed": False,
                        "checkedAt": now_wall,
                        "error": error,
                        "message": error,
                    }
                return dict(self._cached_release)
            self._last_check_error = None
            if not release:
                info = {
                    "status": "no_release",
                    "latestVersion": None,
                    "manifestSha256": None,
                    "suppressed": False,
                    "autoUpdateAllowed": False,
                    "checkedAt": now_wall,
                    "error": None,
                    "message": "CNB 与 GitHub 均未找到 Hub 稳定版清单。",
                }
            else:
                manifest, _, digest = release
                version = manifest["version"]
                suppressed = stable_release.is_update_suppressed(manifest)
                auto_allowed = stable_release.is_auto_update_allowed(manifest)
                has_update = (not suppressed) and (parse_version(version) > parse_version(HUB_VERSION))
                info = {
                    "status": "available" if has_update else "up_to_date",
                    "latestVersion": None if suppressed else version,
                    "manifestSha256": digest if has_update else None,
                    "suppressed": suppressed,
                    "autoUpdateAllowed": auto_allowed,
                    "checkedAt": now_wall,
                    "error": None,
                    "message": "",
                }
            self._cached_release = info
            return dict(info)

    def _refresh_release_cache_sync(self) -> dict:
        try:
            release = _stable_release(_trust_anchor(self.installer.root), root=self.installer.root)
        except HubUpdateError as exc:
            return self._record_release_cache(None, error=exc.message)
        except Exception:
            return self._record_release_cache(None, error="无法获取或验证 Hub 稳定版清单，请稍后重试。")
        return self._record_release_cache(release)

    def _start_background_refresh(self) -> bool:
        with self._cache_lock:
            if self._bg_refresh_thread is not None and self._bg_refresh_thread.is_alive():
                return True
            self._bg_refreshing = True

            def _worker() -> None:
                try:
                    self._refresh_release_cache_sync()
                finally:
                    with self._cache_lock:
                        self._bg_refreshing = False

            t = threading.Thread(target=_worker, name="hub-release-refresh", daemon=True)
            self._bg_refresh_thread = t
            t.start()
            return True

    def stop_background_refresh(self) -> None:
        with self._cache_lock:
            t = self._bg_refresh_thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=2.0)

    def cached_release_status(
        self,
        *,
        start_background_refresh: bool = False,
        skip_refresh: bool = False,
    ) -> dict:
        """Return cached signed Hub release state without blocking on network IO."""
        with self._lock:
            saved = self._saved_status()
        now_mono = float(self._monotonic_clock())
        refreshing = False
        with self._cache_lock:
            cached = dict(self._cached_release) if self._cached_release is not None else None
            last_checked = self._last_checked_at
            last_error = self._last_check_error
            expired = cached is None or now_mono >= self._cache_expires_mono
            refreshing = self._bg_refreshing or (
                self._bg_refresh_thread is not None and self._bg_refresh_thread.is_alive()
            )
        if last_checked is None and isinstance(saved.get("checkedAt"), (int, float)):
            last_checked = int(saved["checkedAt"])

        if saved.get("status") == "installing":
            return {
                "currentVersion": HUB_VERSION,
                "latestVersion": saved.get("latestVersion"),
                "status": "installing",
                "message": saved.get("message") or "",
                "checkedAt": last_checked,
                "refreshing": False,
                "manifestSha256": saved.get("manifestSha256"),
                "suppressed": False,
                "autoUpdateAllowed": False,
                "error": None,
            }

        if (
            start_background_refresh
            and not skip_refresh
            and expired
            and not refreshing
        ):
            refreshing = self._start_background_refresh()

        if cached is not None:
            status = str(cached["status"])
            latest = cached.get("latestVersion")
            digest = cached.get("manifestSha256")
            if status == "available" and latest:
                try:
                    if parse_version(str(latest)) <= parse_version(HUB_VERSION):
                        status = "up_to_date"
                        digest = None
                except ValueError:
                    pass
            return {
                "currentVersion": HUB_VERSION,
                "latestVersion": latest,
                "status": status,
                "message": cached.get("message") or saved.get("message") or "",
                "checkedAt": last_checked,
                "refreshing": refreshing,
                "manifestSha256": digest,
                "suppressed": bool(cached.get("suppressed")),
                "autoUpdateAllowed": bool(cached.get("autoUpdateAllowed")),
                "error": last_error,
            }

        # Seed view from persisted status.json before the first online lookup finishes.
        saved_status = str(saved.get("status") or "idle")
        if saved_status == "available" and not saved.get("manifestSha256"):
            saved_status = "idle"
        return {
            "currentVersion": HUB_VERSION,
            "latestVersion": saved.get("latestVersion"),
            "status": saved_status,
            "message": saved.get("message") or "",
            "checkedAt": last_checked,
            "refreshing": refreshing,
            "manifestSha256": saved.get("manifestSha256"),
            "suppressed": False,
            "autoUpdateAllowed": True,
            "error": saved.get("message") if saved_status == "failed" else None,
        }

    def inspect_release(self) -> dict | None:
        """Fetch and verify the signed stable Hub release pointer without mutating update/status.json."""
        try:
            release = _stable_release(_trust_anchor(self.installer.root), root=self.installer.root)
        except HubUpdateError as exc:
            self._record_release_cache(None, error=exc.message)
            raise
        self._record_release_cache(release)
        if not release:
            return None
        manifest, _, digest = release
        version = manifest["version"]
        return {
            "manifest": manifest,
            "digest": digest,
            "version": version,
            "hasUpdate": parse_version(version) > parse_version(HUB_VERSION),
            "autoUpdateAllowed": stable_release.is_auto_update_allowed(manifest),
            "suppressed": stable_release.is_update_suppressed(manifest),
        }

    def check(self) -> dict:
        with self._lock:
            state = self.status()
            if state["status"] == "installing":
                return state
            checked_at = int(self._wall_clock())
            try:
                release = _stable_release(_trust_anchor(self.installer.root), root=self.installer.root)
            except HubUpdateError as exc:
                self._record_release_cache(None, error=exc.message)
                atomic_write_private_json(
                    self._state_file,
                    {"status": "failed", "message": exc.message, "checkedAt": checked_at},
                )
                raise
            self._record_release_cache(release)
            if not release:
                state = {
                    "status": "no_release",
                    "message": "CNB 与 GitHub 均未找到 Hub 稳定版清单。",
                    "checkedAt": checked_at,
                }
            else:
                manifest, _, digest = release
                if stable_release.is_update_suppressed(manifest):
                    state = {"status": "up_to_date", "checkedAt": checked_at}
                else:
                    version = manifest["version"]
                    state = {"latestVersion": version, "checkedAt": checked_at}
                    if parse_version(version) > parse_version(HUB_VERSION):
                        state.update(status="available", manifestSha256=digest)
                    else:
                        state["status"] = "up_to_date"
            atomic_write_private_json(self._state_file, state)
            return self._public_status(state)

    def install(self, version: str) -> dict:
        with self._lock:
            state = self._saved_status()
            if version and version == state.get("latestVersion") and state["status"] in {"installing", "succeeded"}:
                return self._public_status(state)
            if state["status"] != "available" or state.get("latestVersion") != version:
                raise HubUpdateError("UPDATE_CHECK_REQUIRED", "请先检查可安装的 Hub 版本。", 409)
            pending = {
                "status": "installing",
                "latestVersion": version,
                "manifestSha256": state["manifestSha256"],
                "trigger": "manual",
            }
            atomic_write_private_json(self._state_file, pending)
            try:
                self._start_update_service()
            except (OSError, subprocess.SubprocessError, HubUpdateError) as exc:
                log_utils.log_event(
                    getattr(self.installer, "logger", None),
                    logging.ERROR,
                    "hub_update_service_start_failed",
                    version=version,
                    trigger="manual",
                    exc_type=type(exc).__name__,
                    persist=True,
                )
                message = "无法启动 NAS 系统更新服务，请查看服务状态后重试。"
                atomic_write_private_json(self._state_file, {"status": "failed", "message": message})
                raise HubUpdateError("UPDATE_SERVICE_UNAVAILABLE", message, 503) from exc
            log_utils.log_event(
                getattr(self.installer, "logger", None),
                logging.INFO,
                "hub_update_dispatched",
                version=version,
                trigger="manual",
                persist=True,
            )
            return self._public_status(pending)

    def install_from_auto(self, version: str, manifest_sha256: str) -> dict:
        """Start an unattended Hub upgrade against a verified manifest digest."""
        with self._lock:
            state = self._saved_status()
            if state["status"] == "installing":
                raise HubUpdateError("UPDATE_IN_PROGRESS", "Hub 更新正在进行中。", 409)
            if parse_version(version) <= parse_version(HUB_VERSION):
                raise HubUpdateError("UPDATE_NOT_AVAILABLE", "当前 Hub 已是最新版本。", 409)
            pending = {
                "status": "installing",
                "latestVersion": version,
                "manifestSha256": manifest_sha256,
                "trigger": "auto",
            }
            atomic_write_private_json(self._state_file, pending)
            try:
                self._start_update_service()
            except (OSError, subprocess.SubprocessError, HubUpdateError) as exc:
                log_utils.log_event(
                    getattr(self.installer, "logger", None),
                    logging.ERROR,
                    "hub_update_service_start_failed",
                    version=version,
                    trigger="auto",
                    exc_type=type(exc).__name__,
                    persist=True,
                )
                message = "无法启动 NAS 系统更新服务，请查看服务状态后重试。"
                atomic_write_private_json(self._state_file, {"status": "failed", "message": message})
                raise HubUpdateError("UPDATE_SERVICE_UNAVAILABLE", message, 503) from exc
            log_utils.log_event(
                getattr(self.installer, "logger", None),
                logging.INFO,
                "hub_update_dispatched",
                version=version,
                trigger="auto",
                persist=True,
            )
            return self._public_status(pending)

    def install_for_batch(self, version: str, manifest_sha256: str) -> dict:
        """Start a manual Hub upgrade as the first step of a persisted batch update."""
        with self._lock:
            state = self._saved_status()
            if state["status"] == "installing":
                raise HubUpdateError("UPDATE_IN_PROGRESS", "Hub 更新正在进行中。", 409)
            if parse_version(version) <= parse_version(HUB_VERSION):
                raise HubUpdateError("UPDATE_NOT_AVAILABLE", "当前 Hub 已是最新版本。", 409)
            pending = {
                "status": "installing",
                "latestVersion": version,
                "manifestSha256": manifest_sha256,
                "trigger": "batch",
                "checkedAt": int(self._wall_clock()),
            }
            atomic_write_private_json(self._state_file, pending)
            try:
                self._start_update_service()
            except (OSError, subprocess.SubprocessError, HubUpdateError) as exc:
                log_utils.log_event(
                    getattr(self.installer, "logger", None),
                    logging.ERROR,
                    "hub_update_service_start_failed",
                    version=version,
                    trigger="batch",
                    exc_type=type(exc).__name__,
                    persist=True,
                )
                message = "无法启动 NAS 系统更新服务，请查看服务状态后重试。"
                atomic_write_private_json(self._state_file, {"status": "failed", "message": message})
                raise HubUpdateError("UPDATE_SERVICE_UNAVAILABLE", message, 503) from exc
            log_utils.log_event(
                getattr(self.installer, "logger", None),
                logging.INFO,
                "hub_update_dispatched",
                version=version,
                trigger="batch",
                persist=True,
            )
            return self._public_status(pending)


def run_update(root: Path, user_id: str) -> bool:
    update_logger = log_utils.configure_service_logger(
        "hub-update",
        root=root,
        default_log_dir=native_entry.hub_log_dir(root),
        settings_path=native_entry.hub_log_settings_path(root),
    )
    update_dir = root / HUB_BASE_POSIX.lstrip("/") / "update"
    state_file = update_dir / "status.json"
    try:
        state = read_private_json(state_file, default={})
    except SecurityBoundaryError as exc:
        if exc.code != "CORRUPTED_STATE_JSON":
            raise
        log_utils.log_event(update_logger, logging.WARNING, "hub_update_state_unreadable",
                            error_code=exc.code, persist=True)
        return False
    if not isinstance(state, dict) or state.get("status") != "installing":
        return False
    target_version = str(state.get("latestVersion") or "")
    trigger = str(state.get("trigger") or "manual")
    log_utils.log_event(
        update_logger,
        logging.INFO,
        "hub_update_started",
        from_version=HUB_VERSION,
        to_version=target_version,
        trigger=trigger,
        persist=True,
    )
    last_message = [None]

    def update_status(message: str) -> None:
        if last_message[0] == message:
            return
        last_message[0] = message
        atomic_write_private_json(state_file, {**state, "message": message})

    work = ensure_private_dir(update_dir) / "staging"
    try:
        if work.is_symlink():
            work.unlink()
        elif work.exists():
            shutil.rmtree(work)
        work.mkdir(mode=0o700)
        try:
            _apply_release(
                root,
                user_id,
                state["latestVersion"],
                state.get("manifestSha256"),
                work,
                trigger=trigger,
                on_status=update_status,
            )
        finally:
            shutil.rmtree(work)
    except Exception as exc:
        log_utils.log_event(
            update_logger,
            logging.ERROR,
            "hub_update_failed",
            from_version=HUB_VERSION,
            to_version=target_version,
            trigger=trigger,
            error_code=getattr(exc, "code", None),
            exc_type=type(exc).__name__,
            error=str(exc),
            persist=True,
        )
        message = exc.message if isinstance(exc, HubUpdateError) else "更新包下载、解包或安装失败，请查看更新服务日志。"
        atomic_write_private_json(state_file, {**state, "status": "failed", "message": message})
        return False
    atomic_write_private_json(state_file, {**state, "status": "succeeded", "message": "Hub 更新已安装。"})
    log_utils.log_event(
        update_logger,
        logging.INFO,
        "hub_update_succeeded",
        from_version=HUB_VERSION,
        to_version=target_version,
        trigger=trigger,
        persist=True,
    )
    return True


if __name__ == "__main__":
    sys.exit(0 if run_update(Path("/"), os.environ["NAS_USER_ID"]) else 1)

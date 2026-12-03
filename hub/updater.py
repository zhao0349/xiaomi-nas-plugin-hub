"""Owner-initiated upgrades from the project's signed stable GitHub release."""

from __future__ import annotations

import http.client
import json
import os
import shutil
import subprocess
import sys
import tarfile
import threading
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from .deploy import HUB_BASE_POSIX, TRUSTED_PUBLIC_KEY_POSIX, DeployError, _verify_anchor_permissions
from .security import SecurityBoundaryError, atomic_write_private_json, ensure_private_dir, read_private_json
from .signing import SignatureError, validate_rel_posix_path, verify_detached
from .version import HUB_VERSION, parse_version

REPOSITORY_URL = "https://github.com/zhao0349/xiaomi-nas-plugin-hub"
RELEASE_API = "https://api.github.com/repos/zhao0349/xiaomi-nas-plugin-hub/releases/latest"
ARCHIVE_NAME = "xmhub-bootstrap.tar.gz"
SIGNATURE_NAME = ARCHIVE_NAME + ".sig"
UPDATE_UNIT = "xiaomi-plugin-hub-update.service"


class HubUpdateError(SecurityBoundaryError):
    """Error suitable for the authenticated update API."""


class _ReleaseRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        if target.scheme != "https" or target.netloc not in {
            "github.com", "api.github.com", "release-assets.githubusercontent.com",
            "objects.githubusercontent.com", "github-releases.githubusercontent.com",
        }:
            raise HubUpdateError("UPDATE_REDIRECT_DENIED", "发行附件跳转到了非项目下载服务。", 502)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open_url(url: str):
    request = urllib.request.Request(url, headers={"User-Agent": "Xiaomi-NAS-Plugin-Hub/" + HUB_VERSION})
    return urllib.request.build_opener(_ReleaseRedirect()).open(request, timeout=15)


def _asset_url(tag: str, name: str) -> str:
    return f"{REPOSITORY_URL}/releases/download/{tag}/{name}"


def _latest_release() -> tuple[str, str] | None:
    try:
        with _open_url(RELEASE_API) as response:
            raw = response.read(1024 * 1024 + 1)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        if exc.code in (403, 429):
            raise HubUpdateError("UPDATE_RELEASE_UNAVAILABLE", "GitHub 暂时拒绝查询发行信息，请稍后再试。", 502) from exc
        raise HubUpdateError("UPDATE_RELEASE_UNAVAILABLE", "未能读取 GitHub 发行信息，请稍后再试。", 502) from exc
    except (OSError, http.client.HTTPException) as exc:
        raise HubUpdateError("UPDATE_RELEASE_UNAVAILABLE", "无法连接 GitHub，请检查 NAS 网络后重试。", 502) from exc
    try:
        if len(raw) > 1024 * 1024:
            raise ValueError("oversized response")
        release = json.loads(raw)
        if release["draft"] is not False or release["prerelease"] is not False:
            return None
        tag = release["tag_name"]
        if not isinstance(tag, str):
            raise ValueError("invalid tag")
        version = tag.removeprefix("v")
        if parse_version(version) > parse_version(HUB_VERSION):
            assets = {asset["name"]: asset["browser_download_url"] for asset in release["assets"]}
            if any(assets.get(name) != _asset_url(tag, name) for name in (ARCHIVE_NAME, SIGNATURE_NAME)):
                raise HubUpdateError("UPDATE_ASSETS_MISSING", "该版本缺少正式安装包或分离签名。", 502)
        return tag, version
    except (ValueError, KeyError, TypeError) as exc:
        raise HubUpdateError("UPDATE_RELEASE_INVALID", "GitHub 返回的 Hub 发行信息或版本号无效。", 502) from exc


def _download(url: str, destination: Path, limit: int) -> None:
    with _open_url(url) as source, destination.open("xb") as output:
        size = 0
        while chunk := source.read(1024 * 1024):
            size += len(chunk)
            if size > limit:
                raise HubUpdateError("UPDATE_ASSET_TOO_LARGE", "发行附件超过允许大小。", 502)
            output.write(chunk)


def _unpack(archive: Path, destination: Path) -> None:
    with tarfile.open(archive, "r|gz") as package:
        for entry in package:
            target = destination / validate_rel_posix_path(entry.name)
            if entry.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif entry.isfile():
                target.parent.mkdir(parents=True, exist_ok=True)
                with package.extractfile(entry) as source, target.open("xb") as output:
                    shutil.copyfileobj(source, output)
                target.chmod(0o755 if entry.mode & 0o111 else 0o644)
            else:
                raise ValueError("unexpected bootstrap archive entry")


def _apply_release(root: Path, user_id: str, version: str, work: Path) -> None:
    release = _latest_release()
    if not release or release[1] != version or parse_version(version) <= parse_version(HUB_VERSION):
        raise HubUpdateError("UPDATE_RELEASE_CHANGED", "可安装版本已改变，请重新检查更新。", 409)
    tag, _ = release
    anchor = root / TRUSTED_PUBLIC_KEY_POSIX.lstrip("/")
    try:
        _verify_anchor_permissions(anchor, isolated_root=root != Path("/"))
    except (DeployError, OSError) as exc:
        raise HubUpdateError("UPDATE_TRUST_ANCHOR_INVALID", "设备缺少可用的已固定发行公钥。", 409) from exc
    signature, archive = work / SIGNATURE_NAME, work / ARCHIVE_NAME
    _download(_asset_url(tag, SIGNATURE_NAME), signature, 4096)
    _download(_asset_url(tag, ARCHIVE_NAME), archive, 1024 * 1024 * 1024)
    try:
        verify_detached(archive, signature, anchor)
    except SignatureError as exc:
        raise HubUpdateError("UPDATE_SIGNATURE_INVALID", "设备已固定的发行公钥未能验证安装包签名。", 409) from exc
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
        try:
            failure = json.loads(proc.stdout)
            reason = failure["errorCode"]
            print(failure["error"], file=sys.stderr, flush=True)
        except (ValueError, KeyError, TypeError):
            print(proc.stderr[-2048:], file=sys.stderr, flush=True)
            reason = "DEPLOY_FAILED"
        raise HubUpdateError("UPDATE_DEPLOY_FAILED", f"Hub 升级失败（{reason}），请查看更新服务日志。", 500)


class HubUpdater:
    def __init__(self, installer):
        self.installer = installer
        self._lock = threading.RLock()

    @property
    def _state_file(self) -> Path:
        return self.installer.hub_root / "update" / "status.json"

    def _update_unit_active(self) -> bool:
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

    def status(self) -> dict:
        with self._lock:
            state = read_private_json(self._state_file, default={"status": "idle"})
            if state["status"] == "installing":
                try:
                    active = self._update_unit_active()
                except (OSError, subprocess.SubprocessError) as exc:
                    raise HubUpdateError("UPDATE_SERVICE_UNAVAILABLE", "未能查询系统更新服务状态。", 503) from exc
                if not active:
                    # The worker may have published its result just before systemd exited.
                    state = read_private_json(self._state_file)
                    if state["status"] == "installing":
                        state.update(status="failed", message="上次 Hub 更新已中断，请重新检查更新。")
                        atomic_write_private_json(self._state_file, state)
            if state["status"] == "available" and parse_version(state["latestVersion"]) <= parse_version(HUB_VERSION):
                state = {"status": "up_to_date", "latestVersion": state["latestVersion"]}
            return {"currentVersion": HUB_VERSION, **state}

    def check(self) -> dict:
        with self._lock:
            state = self.status()
            if state["status"] == "installing":
                return state
            try:
                release = _latest_release()
            except HubUpdateError as exc:
                atomic_write_private_json(self._state_file, {"status": "failed", "message": exc.message})
                raise
            if not release:
                state = {"status": "no_release", "message": "项目目前尚无可获取的公开稳定版。"}
            else:
                _, version = release
                state = {"latestVersion": version}
                state["status"] = "available" if parse_version(version) > parse_version(HUB_VERSION) else "up_to_date"
            atomic_write_private_json(self._state_file, state)
            return {"currentVersion": HUB_VERSION, **state}

    def install(self, version: str) -> dict:
        with self._lock:
            state = self.status()
            if version and version == state.get("latestVersion") and state["status"] in {"installing", "succeeded"}:
                return state
            if state["status"] != "available" or state.get("latestVersion") != version:
                raise HubUpdateError("UPDATE_CHECK_REQUIRED", "请先检查可安装的 Hub 版本。", 409)
            pending = {"status": "installing", "latestVersion": version}
            atomic_write_private_json(self._state_file, pending)
            try:
                self._start_update_service()
            except (OSError, subprocess.SubprocessError, HubUpdateError) as exc:
                message = "无法启动 NAS 系统更新服务，请查看服务状态后重试。"
                atomic_write_private_json(self._state_file, {"status": "failed", "message": message})
                raise HubUpdateError("UPDATE_SERVICE_UNAVAILABLE", message, 503) from exc
            return {"currentVersion": HUB_VERSION, **pending}


def run_update(root: Path, user_id: str) -> bool:
    update_dir = root / HUB_BASE_POSIX.lstrip("/") / "update"
    state_file = update_dir / "status.json"
    state = read_private_json(state_file, default={})
    if state.get("status") != "installing":
        return False
    work = ensure_private_dir(update_dir) / "staging"
    try:
        if work.exists():
            shutil.rmtree(work)
        work.mkdir(mode=0o700)
        try:
            _apply_release(root, user_id, state["latestVersion"], work)
        finally:
            shutil.rmtree(work)
    except Exception as exc:
        print(f"Hub update failed: {exc}", file=sys.stderr, flush=True)
        message = exc.message if isinstance(exc, HubUpdateError) else "更新包下载、解包或安装失败，请查看更新服务日志。"
        atomic_write_private_json(state_file, {**state, "status": "failed", "message": message})
        return False
    atomic_write_private_json(state_file, {**state, "status": "succeeded", "message": "Hub 更新已安装。"})
    return True


if __name__ == "__main__":
    sys.exit(0 if run_update(Path("/"), os.environ["NAS_USER_ID"]) else 1)

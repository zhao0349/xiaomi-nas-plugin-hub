"""Owner-initiated upgrades from the project's signed stable release manifest."""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from . import stable_release
from .deploy import HUB_BASE_POSIX, TRUSTED_PUBLIC_KEY_POSIX, DeployError, _verify_anchor_permissions
from .security import SecurityBoundaryError, atomic_write_private_json, ensure_private_dir, read_private_json
from .signing import SignatureError, require_p256_public_key, validate_rel_posix_path, verify_detached
from .version import HUB_VERSION, parse_version

REPOSITORY_URL = "https://github.com/zhao0349/xiaomi-nas-plugin-hub"
GITEE_URL = "https://gitee.com/zhao0349/xiaomi-nas-plugin-hub"
STABLE_CHANNELS = {
    REPOSITORY_URL: "https://raw.githubusercontent.com/zhao0349/xiaomi-nas-plugin-hub/hub-stable",
    GITEE_URL: GITEE_URL + "/raw/hub-stable",
}
ARCHIVE_NAME = stable_release.ARCHIVE_NAME
SIGNATURE_NAME = ARCHIVE_NAME + ".sig"
UPDATE_UNIT = "xiaomi-plugin-hub-update.service"


class HubUpdateError(SecurityBoundaryError):
    """Error suitable for the authenticated update API."""


class _ReleaseRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        gitee = {"gitee.com", "raw.giteeusercontent.com", "foruda.gitee.com"}
        allowed = gitee if urlsplit(req.full_url).netloc in gitee else {
            "github.com", "api.github.com", "raw.githubusercontent.com", "release-assets.githubusercontent.com",
            "objects.githubusercontent.com", "github-releases.githubusercontent.com",
        }
        if target.scheme != "https" or target.netloc not in allowed:
            raise HubUpdateError("UPDATE_REDIRECT_DENIED", "发行附件跳转到了非项目下载服务。", 502)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open_url(url: str):
    request = urllib.request.Request(url, headers={"User-Agent": "Xiaomi-NAS-Plugin-Hub/" + HUB_VERSION})
    return urllib.request.build_opener(_ReleaseRedirect()).open(request, timeout=15)


def _asset_url(tag: str, name: str, repository: str = REPOSITORY_URL) -> str:
    return f"{repository}/releases/download/{tag}/{name}"


def _trust_anchor(root: Path) -> Path:
    anchor = root / TRUSTED_PUBLIC_KEY_POSIX.lstrip("/")
    try:
        _verify_anchor_permissions(anchor, isolated_root=root != Path("/"))
        require_p256_public_key(anchor)
    except (DeployError, OSError, SignatureError) as exc:
        raise HubUpdateError("UPDATE_TRUST_ANCHOR_INVALID", "设备缺少可用的已固定发行公钥。", 409) from exc
    return anchor


def _stable_release(anchor: Path) -> tuple[dict, str, str] | None:
    missing = 0
    for repository, base in STABLE_CHANNELS.items():
        with tempfile.TemporaryDirectory(prefix="xmhub-stable-") as temp:
            manifest = Path(temp) / stable_release.MANIFEST_NAME
            signature = Path(temp) / stable_release.SIGNATURE_NAME
            try:
                _, digest = _download(f"{base}/{manifest.name}", manifest, 16 * 1024)
                _download(f"{base}/{signature.name}", signature, 4096)
                verify_detached(manifest, signature, anchor)
                return stable_release.parse_stable_release(manifest.read_bytes()), repository, digest
            except urllib.error.HTTPError as exc:
                exc.close()
                if exc.code == 404 and not manifest.exists():
                    missing += 1
            except (OSError, http.client.HTTPException, ValueError, HubUpdateError, SignatureError):
                pass
    if missing == len(STABLE_CHANNELS):
        return None
    raise HubUpdateError("UPDATE_RELEASE_UNAVAILABLE", "无法从 GitHub 或 Gitee 获取并验证 Hub 稳定版清单，请稍后重试。", 502)


def _download(url: str, destination: Path, limit: int) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    with _open_url(url) as source, destination.open("xb") as output:
        while chunk := source.read(1024 * 1024):
            size += len(chunk)
            if size > limit:
                raise HubUpdateError("UPDATE_ASSET_TOO_LARGE", "发行附件超过允许大小。", 502)
            output.write(chunk)
            digest.update(chunk)
    return size, digest.hexdigest()


def _verified_archive(release: dict, preferred: str, anchor: Path, work: Path) -> Path:
    archive, signature = work / ARCHIVE_NAME, work / SIGNATURE_NAME
    failure = None
    for repository in (preferred, *(repo for repo in STABLE_CHANNELS if repo != preferred)):
        archive.unlink(missing_ok=True)
        signature.unlink(missing_ok=True)
        try:
            tag = release["releaseTag"]
            _download(_asset_url(tag, SIGNATURE_NAME, repository), signature, 4096)
            size, digest = _download(_asset_url(tag, ARCHIVE_NAME, repository), archive, release["assetSize"])
            if size != release["assetSize"] or digest != release["sha256"]:
                raise HubUpdateError("UPDATE_ARCHIVE_MISMATCH", "安装包与已验签清单中的长度或摘要不符。", 409)
            verify_detached(archive, signature, anchor)
            return archive
        except SignatureError:
            failure = HubUpdateError("UPDATE_SIGNATURE_INVALID", "设备已固定的发行公钥未能验证安装包签名。", 409)
        except HubUpdateError as exc:
            failure = exc
        except urllib.error.HTTPError as exc:
            exc.close()
        except (OSError, http.client.HTTPException):
            pass
    if failure:
        raise failure
    raise HubUpdateError("UPDATE_ASSETS_UNAVAILABLE", "无法从 GitHub 或 Gitee 下载已验签清单指定的 Hub 安装包与签名。", 502)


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


def _apply_release(root: Path, user_id: str, version: str, checked_digest: str | None, work: Path) -> None:
    anchor = _trust_anchor(root)
    release = _stable_release(anchor)
    if not release:
        raise HubUpdateError("UPDATE_RELEASE_CHANGED", "可安装版本已改变，请重新检查更新。", 409)
    manifest, repository, digest = release
    if (manifest["version"] != version or parse_version(version) <= parse_version(HUB_VERSION)
            or checked_digest is not None and checked_digest != digest):
        raise HubUpdateError("UPDATE_RELEASE_CHANGED", "Hub 稳定版清单已改变，请重新检查更新。", 409)
    archive = _verified_archive(manifest, repository, anchor, work)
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

    def _saved_status(self) -> dict:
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
        if state["status"] == "available":
            if not state.get("manifestSha256"):
                return {"status": "idle"}  # Cached by a version predating signed release pointers.
            if parse_version(state["latestVersion"]) <= parse_version(HUB_VERSION):
                return {"status": "up_to_date", "latestVersion": state["latestVersion"]}
        return state

    @staticmethod
    def _public_status(state: dict) -> dict:
        return {"currentVersion": HUB_VERSION, **{k: v for k, v in state.items() if k != "manifestSha256"}}

    def status(self) -> dict:
        with self._lock:
            return self._public_status(self._saved_status())

    def check(self) -> dict:
        with self._lock:
            state = self.status()
            if state["status"] == "installing":
                return state
            try:
                release = _stable_release(_trust_anchor(self.installer.root))
            except HubUpdateError as exc:
                atomic_write_private_json(self._state_file, {"status": "failed", "message": exc.message})
                raise
            if not release:
                state = {"status": "no_release", "message": "GitHub 和 Gitee 均未找到 Hub 稳定版清单。"}
            else:
                manifest, _, digest = release
                version = manifest["version"]
                state = {"latestVersion": version}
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
            pending = {"status": "installing", "latestVersion": version, "manifestSha256": state["manifestSha256"]}
            atomic_write_private_json(self._state_file, pending)
            try:
                self._start_update_service()
            except (OSError, subprocess.SubprocessError, HubUpdateError) as exc:
                message = "无法启动 NAS 系统更新服务，请查看服务状态后重试。"
                atomic_write_private_json(self._state_file, {"status": "failed", "message": message})
                raise HubUpdateError("UPDATE_SERVICE_UNAVAILABLE", message, 503) from exc
            return self._public_status(pending)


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
            _apply_release(root, user_id, state["latestVersion"], state.get("manifestSha256"), work)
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

"""Declarative bundle-v1 installer, legacy restore handover, and boot recovery manager."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
import urllib.request
from pathlib import Path
from typing import Any

from .manifest import SEMVER_RE, load_verified_catalog, validate_manifest
from .registry import RegistryCoordinator, RegistryError, atomic_write_json
from .signing import SignatureError, extract_verified_bundle, sha256_digest, verify_detached


USER_ID_RE = re.compile(r"^u?[0-9A-Za-z_-]+$")


class HubError(RuntimeError):
    """Raised when a hub install, uninstall, or restore operation fails."""


def _replace_tree_or_file(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    _remove_path(dst)
    if src.is_symlink():
        try:
            dst.symlink_to(os.readlink(src))
            return
        except OSError:
            pass
    if src.is_dir():
        shutil.copytree(src, dst)
    else:
        shutil.copy2(src, dst)


def _remove_path(target: Path) -> None:
    if target.is_symlink() or target.is_file():
        target.unlink()
    elif target.is_dir():
        shutil.rmtree(target)


def _link_or_copy_dir(target_dir: Path, link_path: Path) -> None:
    link_path.parent.mkdir(parents=True, exist_ok=True)
    _remove_path(link_path)
    try:
        link_path.symlink_to(target_dir, target_is_directory=True)
    except OSError:
        shutil.copytree(target_dir, link_path)


class HubInstaller:
    """Manages bundle-v1 installation, legacy restore handover, and boot recovery."""

    def __init__(
        self,
        catalog_dir: Path,
        public_key: Path,
        user_id: str,
        root: Path = Path("/"),
        execute_system: bool = True,
    ) -> None:
        if not USER_ID_RE.fullmatch(user_id):
            raise HubError(f"Invalid Xiaomi user ID: {user_id!r}")
        self.catalog_dir = catalog_dir.resolve()
        self.public_key = public_key.resolve()
        self.user_id = user_id if user_id.startswith("u") else f"u{user_id}"
        self.uid_num = self.user_id.lstrip("u")
        self.root = root.resolve()
        self.execute_system = execute_system

        self.hub_root = self._host("/data/plugin/plugin-hub")
        self.state_dir = self.hub_root / "state"
        self.ui_cache_dir = self.hub_root / "ui-cache"
        self.migrations_dir = self.hub_root / "migrations"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.ui_cache_dir.mkdir(parents=True, exist_ok=True)
        self.migrations_dir.mkdir(parents=True, exist_ok=True)

        self.registry = RegistryCoordinator(
            registry_path=self._host(f"/data/plugin/{self.user_id}.list"),
            lock_path=self._host("/run/lock/minas-plugin-restore.lock"),
        )

    def _host(self, abs_posix: str) -> Path:
        if not abs_posix.startswith("/"):
            raise HubError(f"Expected absolute POSIX path: {abs_posix}")
        return self.root / abs_posix.lstrip("/")

    def _run_cmd(self, cmd: list[str]) -> None:
        if not self.execute_system:
            return
        res = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if res.returncode != 0:
            detail = (res.stderr or res.stdout or "command failed").strip()
            raise HubError(f"{cmd[0]} failed: {detail}")

    def _wait_health(self, url: str, timeout: float = 20.0) -> None:
        deadline = time.monotonic() + timeout
        last_err: Exception | None = None
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(url, timeout=2) as resp:
                    if resp.status < 400:
                        return
                    last_err = HubError(f"HTTP {resp.status}")
            except Exception as exc:
                last_err = exc
            time.sleep(0.3)
        raise HubError(f"Health check failed for {url}: {last_err}")

    def _render_template(self, text: str) -> str:
        return (
            text.replace("__NAS_USER_ID__", self.user_id)
            .replace("__NAS_UID__", self.uid_num)
            .replace("__URL_USER_ID__", self.uid_num)
        )

    def _disarm_legacy_restore(self, plugin_id: str, managed_service: str) -> dict[str, Any]:
        """Take over from legacy minas_plugin deploy2.sh restore service so it cannot resurrect."""
        legacy_restore_unit = self._host(f"/etc/systemd/system/{plugin_id}-restore.service")
        legacy_restore_script = self._host(f"/data/backup/plugins/{plugin_id}/restore.sh")
        legacy_service_unit = self._host(f"/etc/systemd/system/{plugin_id}.service")
        migration_target = self.migrations_dir / plugin_id
        actions: dict[str, Any] = {"disarmed": False, "archived": []}

        if legacy_restore_unit.exists():
            if self.execute_system:
                subprocess.run(
                    ["systemctl", "disable", "--now", f"{plugin_id}-restore.service"],
                    capture_output=True,
                    check=False,
                )
            migration_target.mkdir(parents=True, exist_ok=True)
            archived_unit = migration_target / f"{plugin_id}-restore.service.legacy"
            _replace_tree_or_file(legacy_restore_unit, archived_unit)
            _remove_path(legacy_restore_unit)
            actions["disarmed"] = True
            actions["archived"].append(str(archived_unit))

        if legacy_restore_script.exists():
            migration_target.mkdir(parents=True, exist_ok=True)
            archived_script = migration_target / "restore.sh.legacy"
            _replace_tree_or_file(legacy_restore_script, archived_script)
            _remove_path(legacy_restore_script)
            actions["disarmed"] = True
            actions["archived"].append(str(archived_script))

        if managed_service != f"{plugin_id}.service" and legacy_service_unit.exists():
            if self.execute_system:
                subprocess.run(
                    ["systemctl", "disable", "--now", f"{plugin_id}.service"],
                    capture_output=True,
                    check=False,
                )
            migration_target.mkdir(parents=True, exist_ok=True)
            archived_svc = migration_target / f"{plugin_id}.service.legacy"
            _replace_tree_or_file(legacy_service_unit, archived_svc)
            _remove_path(legacy_service_unit)
            actions["archived"].append(str(archived_svc))

        return actions

    def _find_package(self, package_id: str) -> dict[str, Any]:
        try:
            catalog = load_verified_catalog(self.catalog_dir, self.public_key)
        except SignatureError as exc:
            raise HubError(str(exc)) from exc
        for pkg in catalog["packages"]:
            if pkg["id"] == package_id:
                return pkg
        raise HubError(f"Package not found in catalog: {package_id}")

    def _resolve_catalog_artifact(self, rel_path: str) -> Path:
        candidate = (self.catalog_dir / rel_path).resolve()
        try:
            candidate.relative_to(self.catalog_dir)
        except ValueError as exc:
            raise HubError(f"Catalog artifact escaped catalog directory: {rel_path}") from exc
        if not candidate.is_file():
            raise HubError(f"Missing catalog artifact: {rel_path}")
        return candidate

    def install(self, package_id: str) -> dict[str, Any]:
        pkg = self._find_package(package_id)
        bundle_path = self._resolve_catalog_artifact(pkg["bundle"])
        sig_path = self._resolve_catalog_artifact(pkg["signature"])
        if sha256_digest(bundle_path) != pkg["sha256"]:
            raise HubError("Bundle SHA-256 mismatch")
        try:
            verify_detached(bundle_path, sig_path, self.public_key)
        except SignatureError as exc:
            raise HubError(str(exc)) from exc

        op_id = f"{int(time.time() * 1000)}-{os.getpid()}"
        staging_dir = self.hub_root / "staging" / op_id
        backup_dir = self.hub_root / "backups" / op_id
        staging_dir.mkdir(parents=True, exist_ok=False)
        backup_dir.mkdir(parents=True, exist_ok=False)

        try:
            try:
                extract_verified_bundle(bundle_path, staging_dir)
                raw_manifest = json.loads((staging_dir / "manifest.json").read_text(encoding="utf-8"))
                manifest = validate_manifest(raw_manifest)
            except (OSError, json.JSONDecodeError, SignatureError) as exc:
                raise HubError(f"Invalid bundle manifest or payload: {exc}") from exc

            if manifest["id"] != pkg["id"] or manifest["version"] != pkg["version"]:
                raise HubError("Catalog package identity does not match bundle manifest")

            required_items = (
                "runtime",
                "ui",
                "icon",
                f"config/{manifest['service']}",
                f"config/{manifest['nginx']}",
            )
            for item in required_items:
                if not (staging_dir / item).exists():
                    raise HubError(f"Bundle missing required entry: {item}")

            try:
                current_reg = self.registry.load()
                self.registry.check_conflicts(
                    current_reg, manifest["id"], manifest["pluginId"], manifest["port"]
                )
            except RegistryError as exc:
                raise HubError(str(exc)) from exc

            release_root = self._host(manifest["paths"]["releaseRoot"])
            release_dir = release_root / "releases" / f"{manifest['version']}-{op_id}"
            current_link = release_root / "current"
            ui_key = manifest["paths"]["uiKey"]
            ui_target = self._host(f"/home/{self.user_id}/plugin/{ui_key}/src/ui")
            www_link = self._host(f"/data/plugin/www/{self.user_id}/{ui_key}")
            ui_cache = self.ui_cache_dir / manifest["id"]
            icon_target = self._host(f"/data/plugin/www/icon/{manifest['paths']['iconName']}")
            service_target = self._host(f"/etc/systemd/system/{manifest['service']}")
            nginx_target = self._host(f"/etc/nginx/conf.d/luci/{manifest['nginx']}")
            state_file = self.state_dir / f"{manifest['id']}.json"

            tracked = {
                "ui": ui_target,
                "www": www_link,
                "ui_cache": ui_cache,
                "icon": icon_target,
                "service": service_target,
                "nginx": nginx_target,
                "current": current_link,
                "registry": self.registry.registry_path,
                "state": state_file,
            }
            had_existing: dict[str, bool] = {}
            for key, path in tracked.items():
                had_existing[key] = path.exists() or path.is_symlink()
                if had_existing[key]:
                    _replace_tree_or_file(path, backup_dir / key)

            migration_info = self._disarm_legacy_restore(manifest["id"], manifest["service"])

            try:
                _replace_tree_or_file(staging_dir / "runtime", release_dir)
                _replace_tree_or_file(staging_dir / "ui", ui_cache)
                _replace_tree_or_file(staging_dir / "ui", ui_target)
                _link_or_copy_dir(ui_target, www_link)
                _replace_tree_or_file(staging_dir / "icon", icon_target)

                svc_content = self._render_template(
                    (staging_dir / "config" / manifest["service"]).read_text(encoding="utf-8")
                )
                nginx_content = self._render_template(
                    (staging_dir / "config" / manifest["nginx"]).read_text(encoding="utf-8")
                )
                service_target.parent.mkdir(parents=True, exist_ok=True)
                nginx_target.parent.mkdir(parents=True, exist_ok=True)
                service_target.write_text(svc_content, encoding="utf-8")
                nginx_target.write_text(nginx_content, encoding="utf-8")

                _link_or_copy_dir(release_dir, current_link)

                self._run_cmd(["nginx", "-t"])
                self._run_cmd(["systemctl", "daemon-reload"])
                self._run_cmd(["systemctl", "enable", manifest["service"]])
                self._run_cmd(["systemctl", "restart", manifest["service"]])
                self._run_cmd(["systemctl", "reload", "nginx"])
                if self.execute_system:
                    self._wait_health(f"http://127.0.0.1:{manifest['port']}{manifest['healthPath']}")

                self.registry.upsert_plugin(manifest, self.user_id)
                state_payload = {
                    "managed": True,
                    "installedAt": int(time.time()),
                    "userId": self.user_id,
                    "manifest": manifest,
                    "release": str(release_dir),
                    "legacyMigration": migration_info,
                }
                atomic_write_json(state_file, state_payload, mode=0o600)
            except Exception as exc:
                for key, path in tracked.items():
                    _remove_path(path)
                    if had_existing[key]:
                        _replace_tree_or_file(backup_dir / key, path)
                _remove_path(release_dir)
                if self.execute_system:
                    subprocess.run(["systemctl", "daemon-reload"], check=False)
                    subprocess.run(["nginx", "-t"], check=False)
                    subprocess.run(["systemctl", "restart", manifest["service"]], check=False)
                    subprocess.run(["systemctl", "reload", "nginx"], check=False)
                if isinstance(exc, HubError):
                    raise
                raise HubError(f"Installation failed and was rolled back: {exc}") from exc

            return {
                "ok": True,
                "id": manifest["id"],
                "version": manifest["version"],
                "legacyMigration": migration_info,
            }
        finally:
            shutil.rmtree(staging_dir, ignore_errors=True)

    def uninstall(self, package_id: str) -> dict[str, Any]:
        state_file = self.state_dir / f"{package_id}.json"
        if not state_file.is_file():
            raise HubError(f"Plugin {package_id!r} is not managed by Plugin Hub")
        state = json.loads(state_file.read_text(encoding="utf-8"))
        manifest = validate_manifest(state.get("manifest"))
        release_root = self._host(manifest["paths"]["releaseRoot"])
        releases_root = (release_root / "releases").resolve()
        release_dir = Path(str(state.get("release", ""))).resolve()
        try:
            release_dir.relative_to(releases_root)
        except ValueError as exc:
            raise HubError("Managed release path is outside plugin releaseRoot") from exc

        self._disarm_legacy_restore(manifest["id"], manifest["service"])
        self._run_cmd(["systemctl", "disable", "--now", manifest["service"]])

        ui_key = manifest["paths"]["uiKey"]
        cleanup_paths = [
            self._host(f"/etc/nginx/conf.d/luci/{manifest['nginx']}"),
            self._host(f"/etc/systemd/system/{manifest['service']}"),
            self._host(f"/data/plugin/www/{self.user_id}/{ui_key}"),
            self._host(f"/home/{self.user_id}/plugin/{ui_key}/src/ui"),
            self._host(f"/data/plugin/www/icon/{manifest['paths']['iconName']}"),
            self.ui_cache_dir / manifest["id"],
            release_root / "current",
        ]
        for path in cleanup_paths:
            _remove_path(path)
        if releases_root.is_dir():
            shutil.rmtree(releases_root)

        self.registry.remove_plugin(manifest["id"])
        _remove_path(state_file)

        self._run_cmd(["systemctl", "daemon-reload"])
        self._run_cmd(["nginx", "-t"])
        self._run_cmd(["systemctl", "reload", "nginx"])
        return {"ok": True, "id": package_id, "dataPreserved": True}

    def restore_managed(self) -> dict[str, Any]:
        """Re-materialize volatile UI directories, www links, and .list entries after NAS reboot."""
        restored: list[str] = []
        for state_file in sorted(self.state_dir.glob("*.json")):
            state = json.loads(state_file.read_text(encoding="utf-8"))
            manifest = validate_manifest(state["manifest"])
            plugin_id = manifest["id"]
            ui_key = manifest["paths"]["uiKey"]
            ui_cache = self.ui_cache_dir / plugin_id
            ui_target = self._host(f"/home/{self.user_id}/plugin/{ui_key}/src/ui")
            www_link = self._host(f"/data/plugin/www/{self.user_id}/{ui_key}")

            self._disarm_legacy_restore(plugin_id, manifest["service"])
            if ui_cache.is_dir() and not (ui_target / "index.html").is_file():
                _replace_tree_or_file(ui_cache, ui_target)
            if ui_target.is_dir() and not www_link.exists():
                _link_or_copy_dir(ui_target, www_link)

            self.registry.upsert_plugin(manifest, self.user_id)
            if self.execute_system:
                subprocess.run(["systemctl", "--no-block", "start", manifest["service"]], check=False)
            restored.append(plugin_id)
        return {"ok": True, "restored": restored}

    def installed(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for state_file in sorted(self.state_dir.glob("*.json")):
            try:
                state = json.loads(state_file.read_text(encoding="utf-8"))
                manifest = validate_manifest(state.get("manifest"))
                out[manifest["id"]] = manifest["version"]
            except Exception:
                continue
        return out

    def inventory(self) -> dict[str, dict[str, Any]]:
        result: dict[str, dict[str, Any]] = {}
        for key, record in self.registry.load().items():
            if not isinstance(record, dict):
                continue
            info = record.get("info")
            if not isinstance(info, dict):
                continue
            ver = info.get("version")
            if isinstance(ver, str) and SEMVER_RE.fullmatch(ver):
                result[key] = {"version": ver, "managed": False}
        for key, ver in self.installed().items():
            result[key] = {"version": ver, "managed": True}
        return result

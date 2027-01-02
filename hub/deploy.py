"""Idempotent one-click deployment, preflight, trust anchor, repair, and uninstall for Plugin Hub."""

from __future__ import annotations

import contextlib
import getpass
import json
import logging
import os
import shutil as shutil
import subprocess
import sys
import tempfile
import time
import warnings
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows local test fallback
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None  # type: ignore[assignment]

from . import deploy_cli, deploy_maintenance, deploy_preflight, log_utils, native_entry
from .deploy_cli import (
    _build_parser as _build_parser,
    _detect_lan_ipv4_addresses as _detect_lan_ipv4_addresses,
    _print_human as _print_human,
    _read_lan_cert_fingerprint as _read_lan_cert_fingerprint,
    _resolve_cli_user_id as _resolve_cli_user_id,
)
from .deploy_preflight import (
    CATALOG_POSIX as CATALOG_POSIX,
    CURRENT_POSIX as CURRENT_POSIX,
    DEPLOY_LOCK_POSIX as DEPLOY_LOCK_POSIX,
    EMBEDDED_OFFICIAL_PUBLIC_KEY_SHA256 as EMBEDDED_OFFICIAL_PUBLIC_KEY_SHA256,
    HUB_BASE_POSIX as HUB_BASE_POSIX,
    LIST_FILENAME_RE as LIST_FILENAME_RE,
    MIN_DISK_FREE_BYTES as MIN_DISK_FREE_BYTES,
    NGINX_BIN_CANDIDATES as NGINX_BIN_CANDIDATES,
    NGINX_CONF_POSIX as NGINX_CONF_POSIX,
    RECOMMENDED_DISK_FREE_BYTES as RECOMMENDED_DISK_FREE_BYTES,
    SHA256_HEX_RE as SHA256_HEX_RE,
    SOURCE_PUBLISHER_FILE as SOURCE_PUBLISHER_FILE,
    SYSTEMCTL_BIN_CANDIDATES as SYSTEMCTL_BIN_CANDIDATES,
    TRUST_ANCHOR_FILENAME as TRUST_ANCHOR_FILENAME,
    TRUST_ANCHOR_PATH as TRUST_ANCHOR_PATH,
    TRUSTED_PUBLIC_KEY_POSIX as TRUSTED_PUBLIC_KEY_POSIX,
    USER_ID_RE as USER_ID_RE,
    DeployError as DeployError,
    _find_system_tool as _find_system_tool,
    _load_catalog_public_key_bytes as _load_catalog_public_key_bytes,
    _nearest_existing_dir as _nearest_existing_dir,
    _normalize_sha256_arg as _normalize_sha256_arg,
    _normalize_user_id as _normalize_user_id,
    _read_public_key_bytes as _read_public_key_bytes,
    _repair_runtime as _repair_runtime,
    _safe_hub_current_target as _safe_hub_current_target,
    _safe_target as _safe_target,
    _validate_root as _validate_root,
    _verify_anchor_permissions as _verify_anchor_permissions,
    _verify_catalog_with_pem_bytes as _verify_catalog_with_pem_bytes,
    detect_owner_user_ids as detect_owner_user_ids,
)
from .installer import HubError, HubInstaller, _atomic_write_file_bytes, _mkdir_traversable, _remove_path, _replace_tree_or_file
from .manifest import copy_catalog_index, validate_manifest
from .registry import RegistryError, atomic_write_json
from .security import LanAuthManager, SecurityBoundaryError, read_regular_file_bytes
from .signing import find_openssl as find_openssl

CLI_HANDLED_ERRORS = (HubError, RegistryError, SecurityBoundaryError)


def find_nginx() -> str | None:
    return deploy_preflight.find_nginx(which_fn=shutil.which)


def find_systemctl() -> str | None:
    return deploy_preflight.find_systemctl(which_fn=shutil.which)


def _nginx_bin() -> str:
    return find_nginx() or "nginx"


def _systemctl_bin() -> str:
    return find_systemctl() or "/usr/bin/systemctl"


def resolve_and_verify_trust_anchor(
    *,
    resolved_root: Path,
    isolated_root: bool,
    catalog_dir: Path,
    trusted_public_key: Path | None = None,
    public_key_sha256: str | None = None,
    trust_catalog_key: bool = False,
    rotate_trust_anchor: bool = False,
    require_existing: bool = False,
    allow_rotation: bool = False,
) -> dict[str, Any]:
    return deploy_preflight.resolve_and_verify_trust_anchor(
        resolved_root=resolved_root,
        isolated_root=isolated_root,
        catalog_dir=catalog_dir,
        trusted_public_key=trusted_public_key,
        public_key_sha256=public_key_sha256,
        trust_catalog_key=trust_catalog_key,
        rotate_trust_anchor=rotate_trust_anchor,
        require_existing=require_existing,
        allow_rotation=allow_rotation,
        embedded_official_key_sha256=EMBEDDED_OFFICIAL_PUBLIC_KEY_SHA256,
        verify_anchor_permissions_fn=_verify_anchor_permissions,
    )


def run_preflight(root: Path = Path("/"), *, user_id: str | None = None) -> dict[str, Any]:
    return deploy_preflight.run_preflight(
        root,
        user_id=user_id,
        validate_root_fn=_validate_root,
        verify_anchor_permissions_fn=_verify_anchor_permissions,
        find_systemctl_fn=find_systemctl,
        find_nginx_fn=find_nginx,
        embedded_official_key_sha256=EMBEDDED_OFFICIAL_PUBLIC_KEY_SHA256,
    )


def _resolve_cli_catalog(explicit_catalog: Path | None) -> Path:
    return deploy_cli._resolve_cli_catalog(explicit_catalog, source_root=native_entry.SOURCE)


@contextlib.contextmanager
def _deploy_lock(resolved_root: Path) -> Iterator[None]:
    lock_path = _safe_target(resolved_root, DEPLOY_LOCK_POSIX)
    _mkdir_traversable(lock_path.parent, 0o755)
    flags = (
        os.O_CREAT
        | os.O_RDWR
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    if hasattr(os, "O_BINARY"):
        flags |= getattr(os, "O_BINARY")
    try:
        fd = os.open(lock_path, flags, 0o600)
    except OSError as exc:
        raise DeployError("DEPLOY_LOCK_ERROR", f"Unable to open deploy lock file: {exc}", exit_code=2) from exc

    locked = False
    try:
        if fcntl is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
            except OSError as exc:
                raise DeployError(
                    "DEPLOY_LOCKED",
                    "Another deployment or maintenance operation is currently in progress",
                    exit_code=2,
                ) from exc
        elif msvcrt is not None:
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"\0")
                    os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                locked = True
            except OSError as exc:
                raise DeployError(
                    "DEPLOY_LOCKED",
                    "Another deployment or maintenance operation is currently in progress",
                    exit_code=2,
                ) from exc
        yield
    finally:
        if locked:
            try:
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                elif msvcrt is not None:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        try:
            os.close(fd)
        except OSError:
            pass



def _run_sys(cmd: list[str], *, check_label: str) -> None:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    except OSError as exc:
        raise DeployError("SYSTEM_COMMAND_FAILED", f"{check_label} failed: {exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit={proc.returncode}").strip()
        raise DeployError("SYSTEM_COMMAND_FAILED", f"{check_label} failed: {detail}")


def _hub_was_active(systemctl: str) -> bool:
    try:
        rc = subprocess.run([systemctl, "is-active", "--quiet", "xiaomi-plugin-hub.service"],
                            check=False, capture_output=True).returncode
    except OSError as exc:
        raise DeployError("SYSTEM_COMMAND_FAILED", f"Cannot query Hub service: {exc}") from exc
    if rc not in (0, 3, 4):  # active / inactive / unknown unit
        raise DeployError("SYSTEM_COMMAND_FAILED", f"Cannot query Hub service (exit {rc})")
    return rc == 0


def _probe_hub_health(resolved_root: Path, *, timeout_sec: float = 5.0) -> None:
    sock_path = _safe_target(resolved_root, native_entry.SOCKET)
    deadline = time.monotonic() + timeout_sec
    last_err = "socket not ready"
    while time.monotonic() < deadline:
        if sock_path.exists():
            conn = native_entry.UnixConnection("localhost", timeout=2, socket_path=str(sock_path))
            try:
                conn.request("GET", "/healthz")
                resp = conn.getresponse()
                resp.read()
                if resp.status == 200:
                    return
                last_err = f"HTTP {resp.status}"
            except OSError as exc:
                last_err = str(exc)
            finally:
                conn.close()
        time.sleep(0.2)
    raise DeployError("HEALTHCHECK_FAILED", f"Hub healthz probe failed after deploy: {last_err}")


def _list_valid_managed_plugin_ids(resolved_root: Path, user_id: str | None = None) -> list[str]:
    state_dir = _safe_target(resolved_root, f"{HUB_BASE_POSIX}/state")
    if not state_dir.is_dir():
        return []
    out: list[str] = []
    for state_file in sorted(state_dir.glob("*.json")):
        if state_file.is_symlink() or not state_file.is_file():
            continue
        try:
            raw = read_regular_file_bytes(state_file, max_bytes=1024 * 1024)
            state = json.loads(raw.decode("utf-8"))
            if not isinstance(state, dict) or state.get("managed") is not True:
                continue
            raw_uid = str(state.get("userId") or "").strip()
            norm_uid = raw_uid if raw_uid.startswith("u") else (f"u{raw_uid}" if raw_uid else "")
            if user_id is not None and norm_uid != user_id:
                continue
            manifest = validate_manifest(state.get("manifest"))
            if manifest["id"] == state_file.stem:
                out.append(manifest["id"])
        except Exception:
            continue
    return out


def _record_legacy_plugin_signers(root: Path, managed_ids: list[str], fingerprint: str) -> None:
    publisher = EMBEDDED_OFFICIAL_PUBLIC_KEY_SHA256
    if not publisher:
        # A source deployment initially uses the owner's first pinned key as its publisher.
        # Keep its identity when root changes or withdraws the active market key.
        origin = _safe_target(root, f"{HUB_BASE_POSIX}/{SOURCE_PUBLISHER_FILE}")
        if origin.exists():
            publisher = read_regular_file_bytes(origin, max_bytes=128).decode("ascii").strip()
        else:
            _atomic_write_file_bytes(origin, (fingerprint + "\n").encode("ascii"))
            publisher = fingerprint
    # Older Hub versions recorded the verified manifest but omitted the signer's
    # fingerprint. Preserve that identity before replacing or removing its only key.
    for plugin_id in managed_ids:
        path = _safe_target(root, f"{HUB_BASE_POSIX}/state/{plugin_id}.json")
        state = HubInstaller._read_state_file(path)
        if "signerFingerprint" not in state:
            state.update(signatureStatus="official" if fingerprint == publisher else "thirdParty",
                         signerFingerprint=fingerprint)
            atomic_write_json(path, state, mode=0o600)


def _sync_clean_catalog_dir(source_catalog: Path, dest_catalog: Path) -> None:
    if source_catalog.resolve() == dest_catalog.resolve():
        return
    if dest_catalog.is_symlink():
        raise DeployError("UNSAFE_SYMLINK", f"Refusing symlink catalog directory: {dest_catalog}")
    _mkdir_traversable(dest_catalog.parent, 0o755)
    staging = Path(tempfile.mkdtemp(prefix=".catalog.stage-", dir=dest_catalog.parent))
    stage_dir = staging / "new"
    backup = staging / "previous"
    keep_backup = False
    try:
        copy_catalog_index(source_catalog, stage_dir)
        for item in (stage_dir, *stage_dir.rglob("*")):
            if not item.is_symlink():
                os.chmod(item, 0o755 if item.is_dir() else 0o644)
        if dest_catalog.exists():
            os.replace(dest_catalog, backup)
            keep_backup = True
        try:
            os.replace(stage_dir, dest_catalog)
        except OSError:
            if keep_backup:
                try:
                    os.replace(backup, dest_catalog)
                    keep_backup = False
                except OSError as exc:
                    raise DeployError(
                        "CATALOG_RESTORE_FAILED",
                        f"Could not restore previous catalog; backup retained at {backup}",
                    ) from exc
            raise
        keep_backup = False
    finally:
        # A normal failed publish restores the old catalog. If the restore
        # itself failed, do not destroy the only remaining previous copy.
        _remove_path(stage_dir if keep_backup else staging)


def _ensure_hub_installed(resolved_root: Path) -> None:
    cur_dir = _safe_hub_current_target(resolved_root)
    entry_json = _safe_target(resolved_root, f"{HUB_BASE_POSIX}/native-entry.json")
    if not cur_dir.is_dir() or not entry_json.is_file():
        raise DeployError(
            "HUB_NOT_INSTALLED",
            "Plugin Hub is not installed yet; run 'install' instead of 'upgrade'",
        )


def _run_preflight_or_raise(resolved_root: Path, uid: str) -> dict[str, Any]:
    preflight = run_preflight(resolved_root, user_id=uid)
    if not preflight["ok"]:
        failed_msgs = [f"{c['id']}: {c['summary']}" for c in preflight["checks"] if c["status"] == "fail"]
        raise DeployError(
            "PREFLIGHT_FAILED",
            "Preflight checks failed: " + "; ".join(failed_msgs),
            details={"preflight": preflight},
        )
    return preflight


def _cleanup_stale_deploy_backups(hub_base: Path, *, exclude_name: str | None = None) -> list[str]:
    if hub_base.is_symlink() or not hub_base.is_dir():
        return []
    removed: list[str] = []
    try:
        entries = sorted(hub_base.iterdir(), key=lambda p: p.name)
    except OSError:
        return removed
    for entry in entries:
        if not entry.name.startswith(".deploy-backup-"):
            continue
        if exclude_name is not None and entry.name == exclude_name:
            continue
        try:
            _remove_path(entry)
            removed.append(entry.name)
        except OSError:
            continue
    return removed


def _execute_hub_deploy(
    *,
    action: str,
    user_id: str,
    catalog_dir: Path,
    root: Path = Path("/"),
    execute_system: bool = True,
    trusted_public_key: Path | None = None,
    public_key_sha256: str | None = None,
    trust_catalog_key: bool = False,
    rotate_trust_anchor: bool = False,
    dry_run: bool = False,
    require_existing_hub: bool = False,
    initial_password_reader: Callable[[], str] | None = None,
    _post_install_hook: Callable[[Path], None] | None = None,
) -> dict[str, Any]:
    uid, _ = _normalize_user_id(user_id)
    resolved_root, isolated_root = _validate_root(root)
    effective_execute_system = False if isolated_root else bool(execute_system)

    if require_existing_hub:
        _ensure_hub_installed(resolved_root)

    preflight = _run_preflight_or_raise(resolved_root, uid)

    anchor_res = resolve_and_verify_trust_anchor(
        resolved_root=resolved_root,
        isolated_root=isolated_root,
        catalog_dir=catalog_dir,
        trusted_public_key=trusted_public_key,
        public_key_sha256=public_key_sha256,
        trust_catalog_key=trust_catalog_key,
        rotate_trust_anchor=rotate_trust_anchor,
        require_existing=require_existing_hub,
        allow_rotation=True,
    )

    verified_catalog = anchor_res["verifiedCatalog"]
    package_ids = [p["id"] for p in verified_catalog["packages"]]
    planned_actions = [
        f"trust_anchor:{anchor_res['action']}({anchor_res['sha256']})",
        f"verify_catalog:{len(package_ids)}_packages",
        "sync_hub_runtime_and_catalog",
        "write_systemd_units_cron_nginx_icon",
    ]
    if effective_execute_system:
        planned_actions.extend(["systemctl_daemon_reload", "nginx_test", "restart_hub_service", "reload_nginx", "healthcheck"])

    result_base: dict[str, Any] = {
        "ok": True,
        "action": action,
        "dryRun": bool(dry_run),
        "userId": uid,
        "root": str(resolved_root),
        "isolatedRoot": isolated_root,
        "executeSystem": effective_execute_system,
        "trustAnchor": {
            "action": anchor_res["action"],
            "source": anchor_res["source"],
            "path": anchor_res["anchorPath"],
            "sha256": anchor_res["sha256"],
            "previousSha256": anchor_res["previousSha256"],
        },
        "catalog": {
            "packageCount": len(package_ids),
            "packages": package_ids,
        },
        "preflightSummary": preflight["summary"],
        "plannedActions": planned_actions,
    }
    if dry_run:
        return result_base

    deploy_logger = log_utils.configure_service_logger(
        "hub-deploy",
        root=resolved_root,
        default_log_dir=native_entry.hub_log_dir(resolved_root),
        settings_path=native_entry.hub_log_settings_path(resolved_root),
    )
    log_utils.log_event(
        deploy_logger,
        logging.INFO,
        "hub_deploy_started",
        action=action,
        user_id=uid,
        packages=len(package_ids),
        persist=True,
    )
    with _deploy_lock(resolved_root):
        if require_existing_hub:
            _ensure_hub_installed(resolved_root)
        locked_preflight = _run_preflight_or_raise(resolved_root, uid)
        if catalog_dir.is_symlink() or not catalog_dir.is_dir():
            raise DeployError("INVALID_CATALOG", f"Catalog path is not a regular directory: {catalog_dir}")

        hub_base = _safe_target(resolved_root, HUB_BASE_POSIX)
        _mkdir_traversable(hub_base, 0o755)
        if os.name != "nt":
            try:
                os.chmod(hub_base, 0o755)
            except OSError:
                pass
        backup_dir = Path(tempfile.mkdtemp(prefix=".deploy-backup-", dir=hub_base))
        staged_catalog = backup_dir / "staged-catalog"
        tracked_targets: dict[str, Path] = {}
        existed_before: dict[str, bool] = {}
        backup_ready = False
        succeeded = False
        rollback_errors: list[str] = []
        started_system_changes = False
        touched_hub = False
        was_active = False
        systemctl_bin = _systemctl_bin()

        try:
            copy_catalog_index(catalog_dir.resolve(), staged_catalog)
            locked_anchor_res = resolve_and_verify_trust_anchor(
                resolved_root=resolved_root,
                isolated_root=isolated_root,
                catalog_dir=staged_catalog,
                trusted_public_key=trusted_public_key,
                public_key_sha256=public_key_sha256,
                trust_catalog_key=trust_catalog_key,
                rotate_trust_anchor=rotate_trust_anchor,
                require_existing=require_existing_hub,
                allow_rotation=True,
            )
            if (
                locked_anchor_res["previousSha256"] != anchor_res["previousSha256"]
                or locked_anchor_res["sha256"] != anchor_res["sha256"]
            ):
                raise DeployError(
                    "TRUST_ANCHOR_CHANGED",
                    "Pinned trust anchor changed concurrently before lock acquisition; please re-run",
                    exit_code=2,
                )

            locked_catalog = locked_anchor_res["verifiedCatalog"]
            locked_pkg_ids = [p["id"] for p in locked_catalog["packages"]]
            result_base["trustAnchor"] = {
                "action": locked_anchor_res["action"],
                "source": locked_anchor_res["source"],
                "path": locked_anchor_res["anchorPath"],
                "sha256": locked_anchor_res["sha256"],
                "previousSha256": locked_anchor_res["previousSha256"],
            }
            result_base["catalog"] = {
                "packageCount": len(locked_pkg_ids),
                "packages": locked_pkg_ids,
            }
            result_base["preflightSummary"] = locked_preflight["summary"]

            initial_password = None
            if action == "install":
                auth_path = _safe_target(resolved_root, f"{HUB_BASE_POSIX}/security/lan-auth.json")
                result_base["lanPassword"] = "preserved"
                if not LanAuthManager(auth_path).public_status()["customPasswordConfigured"]:
                    if initial_password_reader is None:
                        raise DeployError(
                            "LAN_PASSWORD_REQUIRED",
                            "安装需要设置局域网管理密码。请在交互式终端运行，或用 --lan-password-stdin 从标准输入提供密码。",
                        )
                    initial_password = initial_password_reader()
                    LanAuthManager.validate_new_password(initial_password)

            tracked_targets = {
                "anchor": _safe_target(resolved_root, TRUST_ANCHOR_PATH),
                "catalog": _safe_target(resolved_root, CATALOG_POSIX),
                "current": _safe_hub_current_target(resolved_root),
                "nginx": _safe_target(resolved_root, NGINX_CONF_POSIX),
                "hub_service": _safe_target(resolved_root, "/etc/systemd/system/xiaomi-plugin-hub.service"),
                "update_service": _safe_target(resolved_root, "/etc/systemd/system/xiaomi-plugin-hub-update.service"),
                "restore_service": _safe_target(resolved_root, "/etc/systemd/system/xiaomi-plugin-hub-restore.service"),
                "restore_cron": _safe_target(resolved_root, "/etc/cron.d/xiaomi-plugin-hub-restore"),
                "boot_script": _safe_target(resolved_root, f"{HUB_BASE_POSIX}/boot-restore.sh"),
                "pool_hotplug": _safe_target(resolved_root, "/etc/syshotplug/pool/50.xiaomi-plugin-hub"),
                "native_access": _safe_target(resolved_root, f"{HUB_BASE_POSIX}/native-access.json"),
                "native_entry": _safe_target(resolved_root, f"{HUB_BASE_POSIX}/native-entry.json"),
                "native_projections": _safe_target(resolved_root, f"{HUB_BASE_POSIX}/native-projections.json"),
                "hub_icon": _safe_target(resolved_root, "/data/plugin/www/icon/pluginhub.icon"),
            }
            existed_before = {k: p.exists() or p.is_symlink() for k, p in tracked_targets.items()}
            if effective_execute_system and existed_before["hub_service"]:
                was_active = _hub_was_active(systemctl_bin)
            for k, target in tracked_targets.items():
                if existed_before[k]:
                    _replace_tree_or_file(target, backup_dir / k, snapshot=True)
            backup_ready = True

            if tracked_targets["current"].resolve() != native_entry.SOURCE.resolve():
                _remove_path(tracked_targets["current"])
            _sync_clean_catalog_dir(staged_catalog, tracked_targets["catalog"])
            native_entry.install(uid, resolved_root, tracked_targets["catalog"])
            if locked_anchor_res["action"] == "rotated":
                _record_legacy_plugin_signers(resolved_root, _list_valid_managed_plugin_ids(resolved_root),
                                              locked_anchor_res["previousSha256"])
            _atomic_write_file_bytes(tracked_targets["anchor"], locked_anchor_res["pemBytes"], mode=0o644)
            if initial_password is not None:
                if effective_execute_system and existed_before["hub_service"]:
                    started_system_changes = touched_hub = True
                    _run_sys(
                        [systemctl_bin, "stop", "xiaomi-plugin-hub.service"],
                        check_label="stop hub before setting LAN password",
                    )
                # A running Hub may have changed the credential while the owner was typing.
                # Take the rollback copy only after that process has stopped.
                auth = LanAuthManager(auth_path)
                if not auth.public_status()["customPasswordConfigured"]:
                    existed_before["lan_auth"] = auth_path.exists()
                    if existed_before["lan_auth"]:
                        _replace_tree_or_file(auth_path, backup_dir / "lan_auth", snapshot=True)
                    tracked_targets["lan_auth"] = auth_path
                    auth.reset_password(initial_password)
                    result_base["lanPassword"] = "configured"
            if _post_install_hook is not None:
                _post_install_hook(resolved_root)

            if effective_execute_system:
                started_system_changes = True
                _run_sys([systemctl_bin, "daemon-reload"], check_label="systemctl daemon-reload")
                _run_sys([_nginx_bin(), "-t"], check_label="nginx -t")
                _run_sys([systemctl_bin, "enable", "xiaomi-plugin-hub-restore.service"], check_label="enable restore service")
                _run_sys([systemctl_bin, "enable", "xiaomi-plugin-hub.service"], check_label="enable hub service")
                touched_hub = True
                _run_sys([systemctl_bin, "restart", "xiaomi-plugin-hub.service"], check_label="restart hub service")
                _run_sys([systemctl_bin, "reload", "nginx"], check_label="reload nginx")
                _probe_hub_health(resolved_root)
            # A rollback to the old runtime can still need its credential until this point.
            (hub_base / "admin-token").unlink(missing_ok=True)
            succeeded = True
        except Exception as exc:
            if backup_ready:
                def recover_command(cmd: list[str]) -> bool:
                    try:
                        _run_sys(cmd, check_label="rollback " + " ".join(cmd[1:]))
                    except DeployError as command_error:
                        rollback_errors.append(str(command_error))
                        return False
                    return True

                if touched_hub or (started_system_changes and not existed_before["hub_service"]):
                    action_args = ["stop"] if existed_before["hub_service"] else ["disable", "--now"]
                    if not recover_command([systemctl_bin, *action_args, "xiaomi-plugin-hub.service"]):
                        raise DeployError(
                            "ROLLBACK_INCOMPLETE", "Unable to stop Hub before restoring its runtime; backup retained",
                            details={"backupPath": str(backup_dir), "rollbackErrors": rollback_errors},
                        ) from exc
                if started_system_changes and not existed_before["restore_service"]:
                    recover_command([systemctl_bin, "disable", "xiaomi-plugin-hub-restore.service"])
                hub_restored = True
                for k, target in tracked_targets.items():
                    try:
                        if existed_before[k]:
                            _replace_tree_or_file(backup_dir / k, target, snapshot=True)
                        else:
                            _remove_path(target)
                    except Exception as restore_error:
                        if k not in {"nginx", "hub_icon", "restore_service", "restore_cron", "boot_script", "pool_hotplug"}:
                            hub_restored = False
                        rollback_errors.append(f"{k}: {restore_error}")
                if started_system_changes:
                    unit_reloaded = recover_command([systemctl_bin, "daemon-reload"])
                    if recover_command([_nginx_bin(), "-t"]):
                        recover_command([systemctl_bin, "reload", "nginx"])
                    if touched_hub and was_active and hub_restored and unit_reloaded:
                        recover_command([systemctl_bin, "restart", "xiaomi-plugin-hub.service"])
                if rollback_errors:
                    log_utils.log_event(
                        deploy_logger,
                        logging.ERROR,
                        "hub_deploy_rollback_incomplete",
                        action=action,
                        error=str(exc),
                        rollback_error_count=len(rollback_errors),
                        persist=True,
                    )
                    raise DeployError(
                        "ROLLBACK_INCOMPLETE", f"{action} failed: {exc}. Backup retained at {backup_dir}",
                        details={"backupPath": str(backup_dir), "rollbackErrors": rollback_errors},
                    ) from exc
                log_utils.log_event(
                    deploy_logger,
                    logging.ERROR,
                    "hub_deploy_failed_rolled_back",
                    action=action,
                    error_code=getattr(exc, "code", None),
                    exc_type=type(exc).__name__,
                    error=str(exc),
                    persist=True,
                )
                if isinstance(exc, DeployError):
                    raise
                raise DeployError("DEPLOY_FAILED", f"{action} failed and was rolled back: {exc}") from exc
            log_utils.log_event(
                deploy_logger,
                logging.ERROR,
                "hub_deploy_failed",
                action=action,
                error_code=getattr(exc, "code", None),
                exc_type=type(exc).__name__,
                error=str(exc),
                persist=True,
            )
            if isinstance(exc, DeployError):
                raise
            raise DeployError("DEPLOY_FAILED", f"{action} failed before applying changes: {exc}") from exc
        finally:
            if not rollback_errors:
                _remove_path(backup_dir)
            if succeeded:
                cleaned_backups = _cleanup_stale_deploy_backups(hub_base, exclude_name=backup_dir.name)
                if cleaned_backups:
                    result_base["cleanedStaleBackups"] = cleaned_backups

    lan_auth_raw = result_base.get("lanPassword")
    lan_auth_state = (
        "configured"
        if lan_auth_raw == "configured"
        else ("preserved" if lan_auth_raw == "preserved" else None)
    )
    log_utils.log_event(
        deploy_logger,
        logging.INFO,
        "hub_deploy_succeeded",
        action=action,
        user_id=uid,
        anchor_action=result_base.get("trustAnchor", {}).get("action"),
        lan_auth_state=lan_auth_state,
        persist=True,
    )
    return result_base


def deploy_install(
    *,
    user_id: str,
    catalog_dir: Path,
    root: Path = Path("/"),
    execute_system: bool = True,
    trusted_public_key: Path | None = None,
    public_key_sha256: str | None = None,
    trust_catalog_key: bool = False,
    rotate_trust_anchor: bool = False,
    dry_run: bool = False,
    initial_password_reader: Callable[[], str] | None = None,
    _post_install_hook: Callable[[Path], None] | None = None,
) -> dict[str, Any]:
    return _execute_hub_deploy(
        action="install",
        user_id=user_id,
        catalog_dir=catalog_dir,
        root=root,
        execute_system=execute_system,
        trusted_public_key=trusted_public_key,
        public_key_sha256=public_key_sha256,
        trust_catalog_key=trust_catalog_key,
        rotate_trust_anchor=rotate_trust_anchor,
        dry_run=dry_run,
        require_existing_hub=False,
        initial_password_reader=initial_password_reader,
        _post_install_hook=_post_install_hook,
    )


def deploy_upgrade(
    *,
    user_id: str,
    catalog_dir: Path,
    root: Path = Path("/"),
    execute_system: bool = True,
    trusted_public_key: Path | None = None,
    public_key_sha256: str | None = None,
    trust_catalog_key: bool = False,
    rotate_trust_anchor: bool = False,
    dry_run: bool = False,
    _post_install_hook: Callable[[Path], None] | None = None,
) -> dict[str, Any]:
    return _execute_hub_deploy(
        action="upgrade",
        user_id=user_id,
        catalog_dir=catalog_dir,
        root=root,
        execute_system=execute_system,
        trusted_public_key=trusted_public_key,
        public_key_sha256=public_key_sha256,
        trust_catalog_key=trust_catalog_key,
        rotate_trust_anchor=rotate_trust_anchor,
        dry_run=dry_run,
        require_existing_hub=True,
        _post_install_hook=_post_install_hook,
    )




def deploy_repair(
    *,
    user_id: str,
    root: Path = Path("/"),
    execute_system: bool = True,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Repair current installed Hub & managed plugins without upgrading or rotating trust anchor."""
    return deploy_maintenance.run_deploy_repair(
        deps=sys.modules[__name__],
        user_id=user_id,
        root=root,
        execute_system=execute_system,
        dry_run=dry_run,
    )


def deploy_uninstall(
    *,
    user_id: str,
    root: Path = Path("/"),
    execute_system: bool = True,
    clean_security: bool = False,
    remove_trust_anchor: bool = False,
    uninstall_plugins: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Controlled withdrawal of Hub entry while preserving user data, configs, and trust anchor by default."""
    return deploy_maintenance.run_deploy_uninstall(
        deps=sys.modules[__name__],
        user_id=user_id,
        root=root,
        execute_system=execute_system,
        clean_security=clean_security,
        remove_trust_anchor=remove_trust_anchor,
        uninstall_plugins=uninstall_plugins,
        dry_run=dry_run,
    )


def _finish_getpass_line() -> None:
    # Match unix_getpass's prompt destination even when stderr goes to a log.
    if os.name == "posix":
        with contextlib.suppress(OSError), open("/dev/tty", "r+b", buffering=0) as tty:
            if tty.isatty():
                tty.write(b"\n")
                return
    with contextlib.suppress(OSError):
        print(file=sys.stderr, flush=True)


def _read_install_password(*, from_stdin: bool, max_attempts: int = 5) -> str:
    def utf8_password(value: str | bytes) -> str:
        if isinstance(value, bytes):
            return value.decode("utf-8")
        # getpass can fall back to sys.stdin, whose default is surrogateescape.
        value.encode("utf-8")
        return value

    attempts = max(1, int(max_attempts))
    redirected = from_stdin and not sys.stdin.isatty()
    try:
        if redirected:
            line = getattr(sys.stdin, "buffer", sys.stdin).readline()
            return utf8_password(line).rstrip("\r\n")
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            for attempt in range(1, attempts + 1):
                remaining = attempts - attempt
                password = utf8_password(getpass.getpass("设置局域网管理密码（至少 12 个字符，输入不回显）："))
                try:
                    LanAuthManager.validate_new_password(password)
                except SecurityBoundaryError:
                    if remaining > 0:
                        print(
                            f"密码长度不足 12 个字符，请重新输入（还可重试 {remaining} 次）。",
                            file=sys.stderr,
                        )
                        continue
                    raise DeployError(
                        "WEAK_PASSWORD",
                        "连续多次输入的管理密码少于 12 个字符，已取消安装。",
                    )
                confirm = utf8_password(getpass.getpass("再次输入局域网管理密码："))
                if password != confirm:
                    if remaining > 0:
                        print(
                            f"两次输入的管理密码不一致，请重新输入（还可重试 {remaining} 次）。",
                            file=sys.stderr,
                        )
                        continue
                    raise DeployError(
                        "PASSWORD_MISMATCH",
                        "连续多次输入的管理密码不一致，已取消安装。",
                    )
                return password
    except UnicodeError as exc:
        if not redirected and isinstance(exc, UnicodeDecodeError):
            # getpass restores echo but skips its final newline if reading fails.
            _finish_getpass_line()
        raise DeployError(
            "LAN_PASSWORD_REQUIRED",
            "管理密码不是有效的 UTF-8，本次未保存密码。请将 SSH 客户端或密码输入文件切换为 UTF-8 后重试。",
        ) from exc
    except (EOFError, KeyboardInterrupt, getpass.GetPassWarning) as exc:
        raise DeployError("PASSWORD_INPUT_CANCELLED", "未能从终端安全读取管理密码，已取消安装。") from exc
    raise DeployError("PASSWORD_INPUT_CANCELLED", "未能从终端安全读取管理密码，已取消安装。")




def main(argv: list[str] | None = None) -> int:
    return deploy_cli.run_cli_main(argv, deps=sys.modules[__name__])


if __name__ == "__main__":
    raise SystemExit(main())

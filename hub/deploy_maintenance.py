"""Hub repair and controlled uninstall flows for Plugin Hub deployment."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from . import log_utils
from .deploy_preflight import (
    CATALOG_POSIX,
    HUB_BASE_POSIX,
    TRUST_ANCHOR_PATH,
    DeployError,
    _normalize_user_id,
    _repair_runtime,
    _safe_target,
)


def run_deploy_repair(
    *,
    deps: Any,
    user_id: str,
    root: Path = Path("/"),
    execute_system: bool = True,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Repair current installed Hub & managed plugins without upgrading or rotating trust anchor."""
    uid, _ = _normalize_user_id(user_id)
    resolved_root, isolated_root = deps._validate_root(root)
    effective_execute_system = False if isolated_root else bool(execute_system)

    deps._run_preflight_or_raise(resolved_root, uid)

    installed_catalog = _safe_target(resolved_root, CATALOG_POSIX)
    anchor_res = deps.resolve_and_verify_trust_anchor(
        resolved_root=resolved_root,
        isolated_root=isolated_root,
        catalog_dir=installed_catalog,
        rotate_trust_anchor=False,
        require_existing=True,
        allow_rotation=False,
    )
    anchor_path = Path(anchor_res["anchorPath"])
    managed_ids = deps._list_valid_managed_plugin_ids(resolved_root, uid)

    planned_actions = [
        f"verify_installed_catalog_against_anchor({anchor_res['sha256']})",
        "rematerialize_hub_runtime_and_boot_restore",
        f"restore_managed_plugins({len(managed_ids)})",
    ]
    if effective_execute_system:
        planned_actions.extend(["systemctl_daemon_reload", "nginx_test", "restart_hub_service", "reload_nginx", "healthcheck"])

    result: dict[str, Any] = {
        "ok": True,
        "action": "repair",
        "dryRun": bool(dry_run),
        "userId": uid,
        "root": str(resolved_root),
        "isolatedRoot": isolated_root,
        "executeSystem": effective_execute_system,
        "trustAnchorSha256": anchor_res["sha256"],
        "managedPlugins": managed_ids,
        "plannedActions": planned_actions,
    }
    if dry_run:
        _repair_runtime(resolved_root)
        return result

    deploy_logger = log_utils.configure_service_logger(
        "hub-deploy",
        root=resolved_root,
        default_log_dir=deps.native_entry.hub_log_dir(resolved_root),
        settings_path=deps.native_entry.hub_log_settings_path(resolved_root),
    )
    log_utils.log_event(
        deploy_logger,
        logging.INFO,
        "hub_repair_started",
        user_id=uid,
        plugins=len(managed_ids),
        persist=True,
    )
    with deps._deploy_lock(resolved_root):
        deps._run_preflight_or_raise(resolved_root, uid)
        installed_catalog = _safe_target(resolved_root, CATALOG_POSIX)
        locked_anchor_res = deps.resolve_and_verify_trust_anchor(
            resolved_root=resolved_root,
            isolated_root=isolated_root,
            catalog_dir=installed_catalog,
            rotate_trust_anchor=False,
            require_existing=True,
            allow_rotation=False,
        )
        if locked_anchor_res["sha256"] != anchor_res["sha256"]:
            raise DeployError(
                "TRUST_ANCHOR_CHANGED",
                "Pinned trust anchor changed concurrently before lock acquisition; please re-run",
                exit_code=2,
            )
        anchor_path = Path(locked_anchor_res["anchorPath"])
        managed_ids = deps._list_valid_managed_plugin_ids(resolved_root, uid)
        result["managedPlugins"] = managed_ids
        installed_runtime = _repair_runtime(resolved_root)
        deps.native_entry.install(uid, resolved_root, installed_catalog, source_root=installed_runtime)
        installer = deps.HubInstaller(
            catalog_dir=installed_catalog,
            public_key=anchor_path,
            user_id=uid,
            root=resolved_root,
            execute_system=effective_execute_system,
            logger=deploy_logger,
        )
        restore_res = installer.restore_managed()
        result["restore"] = restore_res
        if not restore_res.get("ok"):
            log_utils.log_event(
                deploy_logger,
                logging.ERROR,
                "hub_repair_failed",
                failed_count=len(restore_res.get("failed") or []),
                persist=True,
            )
            raise DeployError(
                "REPAIR_RESTORE_FAILED",
                f"Repair failed while restoring managed plugins: {restore_res.get('failed')}",
                details={"repair": result},
            )
        if effective_execute_system:
            systemctl_bin = deps._systemctl_bin()
            deps._run_sys([systemctl_bin, "daemon-reload"], check_label="systemctl daemon-reload")
            deps._run_sys([deps._nginx_bin(), "-t"], check_label="nginx -t")
            deps._run_sys([systemctl_bin, "restart", "xiaomi-plugin-hub.service"], check_label="restart hub service")
            deps._run_sys([systemctl_bin, "reload", "nginx"], check_label="reload nginx")
            deps._probe_hub_health(resolved_root)

        cleaned_backups = deps._cleanup_stale_deploy_backups(_safe_target(resolved_root, HUB_BASE_POSIX))
        if cleaned_backups:
            result["cleanedStaleBackups"] = cleaned_backups

    log_utils.log_event(
        deploy_logger,
        logging.INFO,
        "hub_repair_succeeded",
        user_id=uid,
        restored_count=len(restore_res.get("restored") or []),
        persist=True,
    )
    return result


def run_deploy_uninstall(
    *,
    deps: Any,
    user_id: str,
    root: Path = Path("/"),
    execute_system: bool = True,
    clean_security: bool = False,
    remove_trust_anchor: bool = False,
    uninstall_plugins: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Controlled withdrawal of Hub entry while preserving user data, configs, and trust anchor by default."""
    uid, _ = _normalize_user_id(user_id)
    resolved_root, isolated_root = deps._validate_root(root)
    effective_execute_system = False if isolated_root else bool(execute_system)

    managed_ids = deps._list_valid_managed_plugin_ids(resolved_root, uid)
    preserved = ["/nas/pool0 (all user data)", "Docker containers/volumes/networks", "official Xiaomi apps"]
    if not clean_security:
        preserved.append("Hub security state & session signing key")
    if not remove_trust_anchor:
        preserved.append(TRUST_ANCHOR_PATH)
    if not uninstall_plugins:
        preserved.append("installed managed plugins & configs")
    else:
        preserved.append("uninstalled plugins' persistent configs & state")

    result: dict[str, Any] = {
        "ok": True,
        "action": "uninstall",
        "dryRun": bool(dry_run),
        "userId": uid,
        "root": str(resolved_root),
        "isolatedRoot": isolated_root,
        "executeSystem": effective_execute_system,
        "managedPlugins": managed_ids,
        "willUninstallPlugins": managed_ids if uninstall_plugins else [],
        "willCleanSecurity": bool(clean_security),
        "willRemoveTrustAnchor": bool(remove_trust_anchor),
        "preservedResources": preserved,
    }
    def check_withdrawal(packages: list[str]) -> bool:
        try:
            return deps.native_entry.plan_withdrawal(
                resolved_root, clean_security=clean_security, remove_trust_anchor=remove_trust_anchor,
                removing=tuple(packages) if uninstall_plugins else (),
            ).remove_restore
        except (RuntimeError, OSError) as exc:
            raise DeployError("UNINSTALL_FAILED", str(exc)) from exc

    if dry_run:
        check_withdrawal(managed_ids)
        return result

    deploy_logger = log_utils.configure_service_logger(
        "hub-deploy",
        root=resolved_root,
        default_log_dir=deps.native_entry.hub_log_dir(resolved_root),
        settings_path=deps.native_entry.hub_log_settings_path(resolved_root),
    )
    log_utils.log_event(
        deploy_logger,
        logging.INFO,
        "hub_uninstall_started",
        user_id=uid,
        uninstall_plugins=bool(uninstall_plugins),
        clean_security=bool(clean_security),
        remove_trust_anchor=bool(remove_trust_anchor),
        persist=True,
    )
    with deps._deploy_lock(resolved_root):
        managed_ids = deps._list_valid_managed_plugin_ids(resolved_root, uid)
        result["managedPlugins"] = managed_ids
        result["willUninstallPlugins"] = managed_ids if uninstall_plugins else []
        withdraw_restore = check_withdrawal(managed_ids)
        uninstalled: list[str] = []
        if uninstall_plugins and managed_ids:
            installer = deps.HubInstaller(
                catalog_dir=_safe_target(resolved_root, CATALOG_POSIX),
                public_key=_safe_target(resolved_root, TRUST_ANCHOR_PATH),
                user_id=uid,
                root=resolved_root,
                execute_system=effective_execute_system,
                logger=deploy_logger,
            )
            for pkg_id in managed_ids:
                installer.uninstall(pkg_id, clean_mode="none")
                uninstalled.append(pkg_id)
        result["uninstalledPlugins"] = uninstalled
        systemctl_bin = deps._systemctl_bin()

        if effective_execute_system:
            actions = {"xiaomi-plugin-hub.service": ["disable", "--now"], "xiaomi-plugin-hub-update.service": ["stop"]}
            if withdraw_restore:
                actions["xiaomi-plugin-hub-restore.service"] = ["disable", "--now"]
            for unit, args in actions.items():
                if _safe_target(resolved_root, f"/etc/systemd/system/{unit}").is_file():
                    deps._run_sys([systemctl_bin, *args, unit], check_label=f"stop {unit}")

        # Finish this process's pending writes before withdraw removes Hub logs.
        # If withdraw fails, leave the handler available to record that failure.
        persistent_handlers = [h for h in deploy_logger.handlers
                               if isinstance(h, log_utils.SafePersistentRotatingHandler)]
        for handler in persistent_handlers:
            handler.flush()
        try:
            deps.native_entry.withdraw(
                resolved_root,
                clean_security=clean_security,
                remove_trust_anchor=remove_trust_anchor,
            )
        except RuntimeError as exc:
            log_utils.log_event(
                deploy_logger,
                logging.ERROR,
                "hub_uninstall_failed",
                exc_type=type(exc).__name__,
                error=str(exc),
                persist=True,
            )
            raise DeployError("UNINSTALL_FAILED", str(exc)) from exc

        # The standard logging shutdown hook must not recreate withdrawn files.
        for handler in persistent_handlers:
            deploy_logger.removeHandler(handler)
            handler.close()

        if effective_execute_system:
            deps._run_sys([systemctl_bin, "daemon-reload"], check_label="systemctl daemon-reload")
            deps._run_sys([deps._nginx_bin(), "-t"], check_label="nginx -t")
            deps._run_sys([systemctl_bin, "reload", "nginx"], check_label="reload nginx")

    # Emit completion to journald only so we do not recreate hub-deploy.log after withdraw() removed it.
    log_utils.log_event(
        deploy_logger,
        logging.INFO,
        "hub_uninstall_succeeded",
        user_id=uid,
        uninstalled_count=len(uninstalled),
        persist=False,
    )
    return result

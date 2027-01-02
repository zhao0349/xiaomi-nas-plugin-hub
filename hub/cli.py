"""Command-line entrypoint for Plugin Hub install, uninstall, inventory, and boot restore."""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import tempfile
from pathlib import Path

from . import log_utils, native_entry
from . import diagnostics_v2
from .deploy_lock import DeployError, _deploy_lock
from .diagnostics import (
    DEFAULT_LOG_WINDOW_MINUTES,
    MAX_LOG_WINDOW_MINUTES,
    MIN_LOG_WINDOW_MINUTES,
    collect_diagnostics,
)


def _parse_window_minutes(raw: str) -> int:
    val = int(raw)
    if val != 0 and not MIN_LOG_WINDOW_MINUTES <= val <= 1440:
        raise argparse.ArgumentTypeError(
            "--window-minutes must be 0 or between 5 and 1440"
        )
    return val
from .installer import HubInstaller
from .installer_primitives import HubError, _atomic_write_file_bytes
from .registry import RegistryError
from .security import SecurityBoundaryError
from .signing import SignatureError


def main(argv: list[str] | None = None) -> int:
    os.umask(0o077)
    parser = argparse.ArgumentParser(description="Xiaomi NAS Plugin Hub lifecycle manager")
    parser.add_argument("--catalog-dir", type=Path)
    parser.add_argument(
        "--public-key",
        type=Path,
    )
    parser.add_argument("--user-id", required=True, help="Xiaomi NAS user ID (e.g. u12345 or 12345)")
    parser.add_argument("--root", type=Path, default=Path("/"), help="Filesystem root for isolated testing")
    parser.add_argument(
        "--no-system",
        action="store_true",
        help="Skip systemctl/nginx/health commands (for offline isolated root testing)",
    )

    sub = parser.add_subparsers(dest="command", required=True)
    install_p = sub.add_parser("install")
    install_p.add_argument("package_id")
    install_clean = install_p.add_mutually_exclusive_group()
    install_clean.add_argument(
        "--clean-config",
        action="store_true",
        help="Clean plugin config/state directories before installing",
    )
    install_clean.add_argument(
        "--clean-all",
        action="store_true",
        help="Clean all plugin-owned config/state/managed directories (dockerctl includes compose and bin)",
    )

    uninstall_p = sub.add_parser("uninstall")
    uninstall_p.add_argument("package_id")
    uninstall_clean = uninstall_p.add_mutually_exclusive_group()
    uninstall_clean.add_argument(
        "--clean-config",
        action="store_true",
        help="Clean plugin config/state directories while uninstalling",
    )
    uninstall_clean.add_argument(
        "--clean-all",
        action="store_true",
        help="Clean all plugin-owned config/state/managed directories while uninstalling",
    )

    clean_data_p = sub.add_parser("clean-data")
    clean_data_p.add_argument("package_id")
    clean_data_tier = clean_data_p.add_mutually_exclusive_group(required=True)
    clean_data_tier.add_argument(
        "--clean-config",
        action="store_true",
        help="Clean retained config/state directories for an uninstalled plugin",
    )
    clean_data_tier.add_argument(
        "--clean-all",
        action="store_true",
        help="Clean all plugin-owned retained directories for an uninstalled plugin",
    )

    sub.add_parser("restore")
    sub.add_parser("inventory")
    sub.add_parser("status")

    info_p = sub.add_parser("info")
    info_p.add_argument("package_id")

    proj_p = sub.add_parser("projection")
    proj_sub = proj_p.add_subparsers(dest="projection_action", required=True)
    proj_sub.add_parser("list")
    proj_en = proj_sub.add_parser("enable")
    proj_en.add_argument("package_id")
    proj_dis = proj_sub.add_parser("disable")
    proj_dis.add_argument("package_id")

    webapp_p = sub.add_parser("web-app")
    webapp_sub = webapp_p.add_subparsers(dest="web_app_action", required=True)
    webapp_sub.add_parser("list")
    webapp_pin = webapp_sub.add_parser("pin")
    webapp_pin.add_argument("key")
    webapp_unpin = webapp_sub.add_parser("unpin")
    webapp_unpin.add_argument("key")
    webapp_del = webapp_sub.add_parser("delete")
    webapp_del.add_argument("key")

    diag_p = sub.add_parser("diagnostics")
    diag_p.add_argument("--plugin-id", help="Limit the legacy report to one installed managed plugin")
    diag_p.add_argument("--scope", choices=("overview", "all", "plugins"), help="Create a ZIP diagnostic snapshot")
    diag_p.add_argument("--plugin-ids", nargs="+", help="Installed plugin IDs for --scope plugins")
    diag_p.add_argument(
        "--include-logs",
        action="store_true",
        help="Include bounded, sanitized managed unit logs and current-boot restore logs (default off)",
    )
    diag_p.add_argument(
        "--window-minutes",
        type=_parse_window_minutes,
        default=DEFAULT_LOG_WINDOW_MINUTES,
        help="Log lookback (legacy 5..180; ZIP 5..1440 or 0 for all retained, default 60)",
    )
    diag_p.add_argument(
        "--full-logs",
        action="store_true",
        help="Include full unclipped sanitized logs up to the 16 MiB OOM safety cap (requires --include-logs)",
    )
    diag_p.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional output file path (refuses symlink target or direct parent dir, writes mode 0600)",
    )

    args = parser.parse_args(argv)
    clean_mode = (
        "all"
        if getattr(args, "clean_all", False)
        else ("config" if getattr(args, "clean_config", False) else "none")
    )
    cli_logger = None
    try:
        if args.command == "diagnostics":
            if args.scope:
                if args.plugin_id or args.include_logs or args.full_logs or args.output is None:
                    raise ValueError("--scope requires --output and must not be mixed with legacy flags")
                options = diagnostics_v2.parse_options({"scope": args.scope, "windowMinutes": args.window_minutes,
                                                        "pluginIds": args.plugin_ids or []})
                out = args.output
                if out.suffix.lower() != ".zip" or out.is_symlink() or out.parent.is_symlink():
                    raise ValueError("Choose a regular .zip output path")
                with diagnostics_v2.capture_diagnostics(root=args.root, user_id=args.user_id,
                            execute_system=not args.no_system and args.root == Path("/"), **options) as (report, spool, work):
                    fd, temporary = tempfile.mkstemp(prefix=".diagnostics-", dir=out.parent)
                    try:
                        with os.fdopen(fd, "wb") as dest, diagnostics_v2.build_zip(report, spool, work) as source:
                            shutil.copyfileobj(source, dest, 64 * 1024)
                            dest.flush()
                            os.fsync(dest.fileno())
                        os.replace(temporary, out)
                    finally:
                        Path(temporary).unlink(missing_ok=True)
                    print(json.dumps({"ok": True, "output": str(out), "bytes": out.stat().st_size}, ensure_ascii=False))
                return 0
            if args.plugin_ids is not None or not MIN_LOG_WINDOW_MINUTES <= args.window_minutes <= MAX_LOG_WINDOW_MINUTES:
                parser.error("legacy diagnostics requires window-minutes between 5 and 180")
            report = collect_diagnostics(
                root=args.root,
                catalog_dir=args.catalog_dir,
                public_key=args.public_key,
                user_id=args.user_id,
                execute_system=not args.no_system and args.root == Path("/"),
                plugin_id=args.plugin_id,
                include_logs=bool(args.include_logs),
                window_minutes=args.window_minutes,
                full_logs=bool(args.full_logs),
            )
            payload_text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
            if args.output is not None:
                out_path: Path = args.output
                if out_path.is_symlink() or out_path.parent.is_symlink():
                    raise HubError(f"Refusing symlink diagnostics output path: {out_path}")
                payload_bytes = payload_text.encode("utf-8")
                _atomic_write_file_bytes(out_path, payload_bytes, mode=0o600)
                print(
                    json.dumps(
                        {
                            "ok": True,
                            "output": str(out_path),
                            "bytes": len(payload_bytes),
                            "includeLogs": bool(args.include_logs),
                            "windowMinutes": report.get("options", {}).get("windowMinutes"),
                            "truncated": bool(report.get("truncated")),
                            "schemaVersion": report.get("schemaVersion"),
                        },
                        ensure_ascii=False,
                    )
                )
            else:
                print(payload_text, end="")
            return 0

        if args.command == "restore":
            cli_logger = log_utils.configure_service_logger(
                "hub-restore",
                root=args.root,
                default_log_dir=native_entry.hub_log_dir(args.root),
                settings_path=native_entry.hub_log_settings_path(args.root),
            )
        elif args.command in ("install", "uninstall", "clean-data"):
            cli_logger = log_utils.configure_service_logger(
                "hub",
                root=args.root,
                default_log_dir=native_entry.hub_log_dir(args.root),
                settings_path=native_entry.hub_log_settings_path(args.root),
            )

        installer = HubInstaller(
            catalog_dir=args.catalog_dir or args.root / "data/plugin/plugin-hub/catalog",
            public_key=args.public_key or args.root / "data/plugin/plugin-hub/trusted-repository-public.pem",
            user_id=args.user_id,
            root=args.root,
            execute_system=not args.no_system and args.root == Path("/"),
            logger=cli_logger,
            initial_install_failure_recorder=diagnostics_v2.record_initial_install_failure,
        )
        if args.command == "install":
            with _deploy_lock(installer.root):
                if args.catalog_dir is None:
                    from .distribution import PluginDistribution

                    result = PluginDistribution(installer).install_online(args.package_id, clean_mode=clean_mode)
                else:
                    result = installer.install(args.package_id, clean_mode=clean_mode)
        elif args.command == "uninstall":
            with _deploy_lock(installer.root):
                result = installer.uninstall(args.package_id, clean_mode=clean_mode)
        elif args.command == "clean-data":
            with _deploy_lock(installer.root):
                result = installer.clean_uninstalled_data(args.package_id, clean_mode=clean_mode)
        elif args.command == "restore":
            with _deploy_lock(installer.root):
                result = installer.restore_managed()
        elif args.command in ("status", "info"):
            catalog = None
            if args.catalog_dir is None:
                from .distribution import PluginDistribution

                catalog, _ = PluginDistribution(installer).catalog()
            if args.command == "status":
                result = {"ok": True, "catalog": installer.catalog_status(verified_catalog=catalog)}
            else:
                result = {"ok": True, "plugin": installer.plugin_info(args.package_id, verified_catalog=catalog)}
        elif args.command == "projection":
            if args.projection_action == "list":
                result = {"ok": True, "projections": installer.list_native_projections()}
            else:
                with _deploy_lock(installer.root):
                    result = installer.set_native_projection(
                        args.package_id,
                        enabled=(args.projection_action == "enable"),
                    )
        elif args.command == "web-app":
            from .web_apps import WebAppStore

            store = WebAppStore(
                hub_root=installer.hub_root,
                nas_root=installer.root,
                user_id=installer.user_id,
                state_dir=installer.state_dir,
                registry_path=installer.registry.registry_path,
                sync_projections_cb=installer.sync_native_projections,
                logger=cli_logger,
            )
            if args.web_app_action == "list":
                result = {
                    "ok": True,
                    "apps": [store.serialize_public_app(c, installer.uid_num) for c in store.list_apps()],
                }
            elif args.web_app_action == "pin":
                with _deploy_lock(installer.root):
                    card = store.set_pinned(args.key, True)
                result = {"ok": True, "app": store.serialize_public_app(card, installer.uid_num)}
            elif args.web_app_action == "unpin":
                with _deploy_lock(installer.root):
                    card = store.set_pinned(args.key, False)
                result = {"ok": True, "app": store.serialize_public_app(card, installer.uid_num)}
            else:
                with _deploy_lock(installer.root):
                    result = {"ok": True, **store.delete_app(args.key)}
        else:
            result = {"ok": True, "inventory": installer.inventory()}
    except (DeployError, HubError, RegistryError, SignatureError, SecurityBoundaryError, OSError, ValueError) as exc:
        if cli_logger is not None:
            log_utils.log_event(
                cli_logger,
                logging.ERROR,
                "hub_cli_command_failed",
                command=args.command,
                error_code=getattr(exc, "code", None),
                exc_type=type(exc).__name__,
                error=str(exc),
                persist=True,
            )
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return exc.exit_code if isinstance(exc, DeployError) else 1

    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("ok", True) else 1


if __name__ == "__main__":
    raise SystemExit(main())

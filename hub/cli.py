"""Command-line entrypoint for Plugin Hub install, uninstall, inventory, and boot restore."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from .installer import HubError, HubInstaller
from .registry import RegistryError
from .security import SecurityBoundaryError
from .signing import SignatureError


def main(argv: list[str] | None = None) -> int:
    os.umask(0o077)
    parser = argparse.ArgumentParser(description="Xiaomi NAS Plugin Hub lifecycle manager")
    parser.add_argument("--catalog-dir", type=Path, default=Path("/data/plugin/plugin-hub/catalog"))
    parser.add_argument(
        "--public-key",
        type=Path,
        default=Path("/data/plugin/plugin-hub/catalog/repository-public.pem"),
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

    sub.add_parser("restore")
    sub.add_parser("inventory")
    sub.add_parser("status")

    args = parser.parse_args(argv)
    clean_mode = (
        "all"
        if getattr(args, "clean_all", False)
        else ("config" if getattr(args, "clean_config", False) else "none")
    )
    try:
        installer = HubInstaller(
            catalog_dir=args.catalog_dir,
            public_key=args.public_key,
            user_id=args.user_id,
            root=args.root,
            execute_system=not args.no_system,
        )
        if args.command == "install":
            result = installer.install(args.package_id, clean_mode=clean_mode)
        elif args.command == "uninstall":
            result = installer.uninstall(args.package_id, clean_mode=clean_mode)
        elif args.command == "restore":
            result = installer.restore_managed()
        elif args.command == "status":
            result = {"ok": True, "catalog": installer.catalog_status()}
        else:
            result = {"ok": True, "inventory": installer.inventory()}
    except (HubError, RegistryError, SignatureError, SecurityBoundaryError, OSError, ValueError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 1

    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("ok", True) else 1


if __name__ == "__main__":
    raise SystemExit(main())

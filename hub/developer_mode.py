#!/usr/bin/env python3
"""Root SSH approval for custom plugin installation and software sources."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    _pkg_dir = Path(__file__).resolve().parent
    _pkg_root = _pkg_dir.parent
    sys.path[:] = [p for p in sys.path if p == "" or Path(p).resolve() != _pkg_dir]
    if (_pkg_root / "hub" / "__init__.py").is_file() and str(_pkg_root) not in sys.path:
        sys.path.insert(0, str(_pkg_root))

from hub import log_utils
from hub.installer import HubError
from hub.native_entry import hub_log_dir, hub_log_settings_path
from hub.root_approval import RootApprovalStore
from hub.security import SecurityBoundaryError


def _dev_log(level: int, event: str, *, persist: bool = False, **fields: Any) -> None:
    log_utils.log_event(
        log_utils.get_service_logger("hub", default_log_dir=hub_log_dir(), settings_path=hub_log_settings_path()),
        level,
        event,
        persist=persist,
        **fields,
    )


class DeveloperModeStore(RootApprovalStore):
    name = "developer-mode"
    label = "开发者模式"
    error_prefix = "DEVELOPER_MODE"
    status_key = "developerMode"
    cli_command = "python3 /data/plugin/plugin-hub/current/hub/developer_mode.py"

    def get_status(self) -> dict[str, Any]:
        return {
            **super().get_status(),
            "sshRequestCommand": f"{self.cli_command} request",
            "sshRevokeCommand": f"{self.cli_command} revoke",
        }

    def request_cli(self) -> dict[str, Any]:
        self._require_root_for_cli()
        return self._apply_transition("request")

    def require_source_permission(self) -> None:
        if not self.is_enabled():
            raise HubError("请先开启开发者模式，再添加或启用自定义软件源。",
                           code="DEVELOPER_MODE_REQUIRED", status_code=403)

    @contextmanager
    def source_change(self) -> Iterator[None]:
        # Serialize the subscription write with developer-mode revocation.
        with self._locked_update():
            self.require_source_permission()
            yield


def main(
    argv: list[str] | None = None,
    *,
    state_dir: Path = Path("/data/plugin/plugin-hub/security"),
    euid_getter: Callable[[], int] | None = None,
) -> int:
    state_parent = argparse.ArgumentParser(add_help=False)
    state_parent.add_argument("--state-dir", type=Path, default=argparse.SUPPRESS)

    parser = argparse.ArgumentParser(
        description="Out-of-band root SSH authorization CLI for the Hub's developer mode",
        parents=[state_parent],
    )
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("status", parents=[state_parent], help="Show live developer-mode status JSON")
    sub.add_parser("request", parents=[state_parent], help="Request a 10-minute code for SSH approval (root only)")
    approve = sub.add_parser("approve", parents=[state_parent], help="Approve a pending request (root only)")
    approve.add_argument("--code", required=True, help="Code from the pending web or SSH request")
    approve.add_argument("--ttl-hours", type=float, default=None, help="Optional expiry hours")
    sub.add_parser("revoke", parents=[state_parent], help="Revoke developer mode back to DISABLED (root only)")

    args = parser.parse_args(argv)
    effective_state_dir = getattr(args, "state_dir", state_dir)
    store = (
        DeveloperModeStore(effective_state_dir)
        if euid_getter is None
        else DeveloperModeStore(effective_state_dir, euid_getter=euid_getter)
    )
    old_umask = None if args.action == "status" else os.umask(0o077)
    try:
        if args.action == "status":
            status = store.get_status()
        elif args.action == "request":
            status = store.request_cli()
            _dev_log(
                logging.INFO,
                "developer_mode_action",
                source="cli",
                action="request",
                state=status.get("state"),
                persist=True,
            )
        elif args.action == "approve":
            status = store.approve_cli(args.code, ttl_hours=args.ttl_hours)
            _dev_log(
                logging.INFO,
                "developer_mode_action",
                source="cli",
                action="approve",
                state=status.get("state"),
                persist=True,
            )
        else:
            status = store.revoke_cli()
            _dev_log(
                logging.INFO,
                "developer_mode_action",
                source="cli",
                action="revoke",
                state=status.get("state"),
                persist=True,
            )
    except SecurityBoundaryError as exc:
        print(json.dumps({"ok": False, "errorCode": exc.code, "error": exc.message}, ensure_ascii=False), file=sys.stderr)
        return 1
    finally:
        if old_umask is not None:
            os.umask(old_umask)
    print(json.dumps({"ok": True, "developerMode": status}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

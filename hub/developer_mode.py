"""Root SSH approval for custom plugin installation and software sources."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from .installer import HubError
from .root_approval import RootApprovalStore
from .security import SecurityBoundaryError


class DeveloperModeStore(RootApprovalStore):
    name = "developer-mode"
    label = "开发者模式"
    error_prefix = "DEVELOPER_MODE"
    status_key = "developerMode"
    cli_command = "cd /data/plugin/plugin-hub/current && python3 -m hub.developer_mode"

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


def main(argv: list[str] | None = None, *, state_dir: Path = Path("/data/plugin/plugin-hub/security")) -> int:
    parser = argparse.ArgumentParser(description="Approve the Hub's developer mode over root SSH")
    sub = parser.add_subparsers(dest="action", required=True)
    approve = sub.add_parser("approve", help="Approve a pending request from the custom installation dialog")
    approve.add_argument("--code", required=True)
    args = parser.parse_args(argv)
    os.umask(0o077)
    try:
        status = DeveloperModeStore(state_dir).approve_cli(args.code)
    except SecurityBoundaryError as exc:
        print(json.dumps({"ok": False, "errorCode": exc.code, "error": exc.message}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps({"ok": True, "developerMode": status}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Dockerctl-specific out-of-band root approval store for host-privilege mode."""

from __future__ import annotations

from typing import Any

from shared.plugin_runtime.root_approval import PENDING_TTL_SEC, RootApprovalStore

HOST_PRIVILEGE_PENDING_TTL_SEC = PENDING_TTL_SEC


class HostPrivilegeStore(RootApprovalStore):
    name = "host-privilege"
    label = "宿主级权限模式"
    error_prefix = "HOST_PRIVILEGE"
    status_key = "hostPrivilege"
    cli_command = "python3 /data/plugin/dockerctl/current/server.py host-privilege"

    def get_status(self) -> dict[str, Any]:
        return {
            **super().get_status(),
            "sshRequestCommand": f"{self.cli_command} request",
            "sshRevokeCommand": f"{self.cli_command} revoke",
        }

    def request_cli(self) -> dict[str, Any]:
        self._require_root_for_cli()
        return self._apply_transition("request")

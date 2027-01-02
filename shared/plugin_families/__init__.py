"""Registered sibling plugin family namespace (engines migrate here in R5).

Each family under ``shared/plugin_families/<family>/`` may only be imported or
vendored by its registered member plugins, enforced by
``scripts/check_refactor_gate.py`` and ``scripts/build_catalog.py``.
"""

from __future__ import annotations

REGISTERED_PLUGIN_FAMILIES: dict[str, frozenset[str]] = {
    "cloudsync": frozenset({"115sync", "aliyundrivesync"}),
    "downloader": frozenset({"qbittorrent", "motrix"}),
    "xiaomi_account": frozenset({"micloudbackup", "songloft"}),
}

__all__ = ["REGISTERED_PLUGIN_FAMILIES"]

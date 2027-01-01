#!/usr/bin/env python3
"""Classify changed repository paths for Windows Companion CI gating."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Iterable

# Explicit allowlist of non-hub files audited against the Windows companion
# build, verification, OpenSSL discovery parity, and standalone TLS E2E closure.
# Isolated from scripts/ci_classify_scope.py so frontend/UI smoke rule edits
# do not trigger Windows companion builds.
WINDOWS_FILES = frozenset(
    {
        ".gitattributes",
        ".github/release-signing.pub",
        ".github/workflows/windows-companion.yml",
        "COPYING.md",
        "LICENSE",
        "adapters/devicemanager/assets/devicemanager.png",
        "scripts/build_pcbackup_companion.py",
        "scripts/ci_classify_windows_scope.py",
        "scripts/download_plugin_sdk.py",
        "scripts/e2e_pcbackup_windows_exe.py",
        "scripts/verify_pcbackup_companion.py",
        "tests/_pcbackup_tls.py",
        "tests/test_openssl_discovery_parity.py",
        "tests/test_pcbackup_companion.py",
    }
)

# Explicit allowlist of hub/ files in the Windows companion build, signing,
# standalone TLS helper, version, and PCBackup service runtime closure.
WINDOWS_HUB_FILES = frozenset(
    {
        "hub/__init__.py",
        "hub/VERSION",
        "hub/http_delivery.py",
        "hub/lan_tls.py",
        "hub/log_utils.py",
        "hub/registry.py",
        "hub/security.py",
        "hub/services/__init__.py",
        "hub/services/pcbackup_service.py",
        "hub/signing.py",
        "hub/version.py",
    }
)


def needs_windows(path: str) -> bool:
    if path in WINDOWS_FILES or path in WINDOWS_HUB_FILES or path.startswith("companion/"):
        return True
    if path.startswith("adapters/pcbackup/"):
        return not path.startswith("adapters/pcbackup/ui/")
    return False


def classify_windows_scope(
    *,
    event_name: str,
    ref_name: str,
    docs_only: bool,
    paths: Iterable[str] | None,
) -> dict[str, bool]:
    force_full = (
        event_name in {"workflow_dispatch", "merge_group"}
        or ref_name.startswith("refs/tags/")
    )

    if force_full:
        windows_needed = True
    elif docs_only:
        windows_needed = False
    elif paths is None:
        windows_needed = True
    else:
        path_list = [p for p in paths if p]
        if not path_list:
            windows_needed = True
        else:
            windows_needed = any(needs_windows(path) for path in path_list)

    return {
        "windows_needed": windows_needed,
        "force_full": force_full,
    }


def main() -> int:
    event = os.environ["EVENT_NAME"]
    ref_name = os.environ["REF_NAME"]
    docs_only = os.environ.get("DOCS_ONLY") == "true"
    path_file = Path(os.environ["RUNNER_TEMP"]) / "non-doc-paths"

    paths: list[str] | None
    if not path_file.is_file():
        paths = None
    else:
        paths = [
            os.fsdecode(path)
            for path in path_file.read_bytes().split(b"\0")
            if path
        ]

    result = classify_windows_scope(
        event_name=event,
        ref_name=ref_name,
        docs_only=docs_only,
        paths=paths,
    )

    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        for key in ("windows_needed", "force_full"):
            output.write(f"{key}={str(result[key]).lower()}\n")

    print(
        f"Windows required: {result['windows_needed']}; "
        f"force full: {result['force_full']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Classify changed repository paths for CI validation job gating."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Iterable

# Positive trigger rules audited against the Windows companion build/E2E
# closure, frontend build gate, and scripts/ui_smoke_walkthrough.py.
# Missing or empty diff info safely falls back to running all checks.
WINDOWS_FILES = frozenset(
    {
        ".gitattributes",
        ".github/release-signing.pub",
        ".github/workflows/windows-companion.yml",
        "COPYING.md",
        "LICENSE",
        "adapters/devicemanager/assets/devicemanager.png",
        "hub/services/__init__.py",
        "hub/services/pcbackup_service.py",
        "scripts/build_pcbackup_companion.py",
        "scripts/ci_classify_scope.py",
        "scripts/download_plugin_sdk.py",
        "scripts/e2e_pcbackup_windows_exe.py",
        "scripts/verify_pcbackup_companion.py",
        "tests/_helpers.py",
        "tests/_pcbackup_tls.py",
        "tests/test_pcbackup_companion.py",
        "tests/test_release_command.py",
    }
)

UI_SMOKE_FILES = frozenset(
    {
        ".github/workflows/ci.yml",
        ".nvmrc",
        "adapters/devicemanager/runtime/server.py",
        "adapters/qbittorrent/licenses/qbittorrent-tray.svg",
        "package.json",
        "package-lock.json",
        "scripts/chromium_cdp.py",
        "scripts/ci_classify_scope.py",
        "scripts/ui_smoke_walkthrough.py",
        "tests/webapp_shell_copy.html",
        "tsconfig.json",
        "vite.config.mts",
    }
)

# scripts/ui_smoke_walkthrough.py runs the real offline Hub & plugin service
# backends under hub/. Only modules outside its runtime import closure are
# excluded below.
UI_SMOKE_DIRS = (
    "frontend/",
    "assets/icons/",
    "hub/",
)

UI_SMOKE_EXCLUDED_FILES = frozenset(
    {
        "frontend/src/workbenches/MiCloudBackupWorkbench.tsx",
        "frontend/src/workbenches/SongloftWorkbench.tsx",
        "hub/cli.py",
        "hub/services/xiaomi_auth.py",
        "hub/services/xiaomi_crypto.py",
        "hub/services/xiaomi_e2ee.py",
    }
)

# Songloft and MiCloudBackup are not mounted in scripts/ui_smoke_walkthrough.py.
# Their UI components and adapters/micloudbackup/ui/styles.css are covered by
# scripts/check_picker_interactions.py in verify-frontend instead.
# If either plugin is mounted later, editing scripts/ui_smoke_walkthrough.py
# triggers UI smoke and the corresponding exclusion should be removed in the
# same change.
UI_SMOKE_EXCLUDED_DIRS = (
    "adapters/songloft/",
    "adapters/micloudbackup/",
    "frontend/src/workbenches/micloudbackup/",
    "frontend/src/workbenches/songloft/",
)

FRONTEND_FILES = frozenset(
    {
        ".github/workflows/ci.yml",
        ".nvmrc",
        "adapters/motrix/assets/motrix.png",
        "adapters/qbittorrent/licenses/qbittorrent-tray.svg",
        "package.json",
        "package-lock.json",
        "scripts/check_picker_interactions.py",
        "scripts/chromium_cdp.py",
        "scripts/ci_classify_scope.py",
        "tests/test_frontend_build_gate.py",
        "tsconfig.json",
        "vite.config.mts",
    }
)

FRONTEND_DIRS = (
    "frontend/",
    "hub/web/",
    "assets/icons/",
)


def _matches_adapter_subdir(path: str, subdirs: tuple[str, ...]) -> bool:
    parts = path.split("/")
    return len(parts) >= 4 and parts[0] == "adapters" and bool(parts[1]) and parts[2] in subdirs


def needs_windows(path: str) -> bool:
    if path in WINDOWS_FILES or path.startswith("companion/"):
        return True
    if path.startswith("adapters/pcbackup/"):
        return not path.startswith("adapters/pcbackup/ui/")
    # Shared Hub core modules & metadata under hub/ (excluding hub/web/
    # and unrelated plugin services under hub/services/).
    if path.startswith("hub/") and not path.startswith(("hub/web/", "hub/services/")):
        return True
    return False


def needs_ui_smoke(path: str) -> bool:
    if path in UI_SMOKE_FILES:
        return True
    if path in UI_SMOKE_EXCLUDED_FILES or path.startswith(UI_SMOKE_EXCLUDED_DIRS):
        return False
    if path.startswith("frontend/") and path.endswith((".test.ts", ".test.tsx")):
        return False
    if path.startswith(UI_SMOKE_DIRS):
        return True
    return _matches_adapter_subdir(path, ("ui", "assets"))


def needs_frontend(path: str) -> bool:
    if path in FRONTEND_FILES:
        return True
    if path.startswith("eslint.config.") and "/" not in path:
        return True
    if path.startswith(FRONTEND_DIRS):
        return True
    return _matches_adapter_subdir(path, ("ui",))


def classify_validation_scope(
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
    is_main_push = event_name == "push" and ref_name == "refs/heads/main"

    if force_full:
        windows_needed = True
        ui_smoke_needed = True
        frontend_needed = True
    elif docs_only:
        windows_needed = False
        ui_smoke_needed = False
        frontend_needed = False
    elif paths is None:
        windows_needed = True
        ui_smoke_needed = True
        frontend_needed = True
    else:
        path_list = [p for p in paths if p]
        if not path_list:
            windows_needed = True
            ui_smoke_needed = True
            frontend_needed = True
        else:
            windows_needed = any(needs_windows(path) for path in path_list)
            ui_smoke_needed = any(needs_ui_smoke(path) for path in path_list)
            frontend_needed = any(needs_frontend(path) for path in path_list)

    if is_main_push:
        ui_smoke_needed = True
        frontend_needed = True

    return {
        "windows_needed": windows_needed,
        "ui_smoke_needed": ui_smoke_needed,
        "frontend_needed": frontend_needed,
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

    result = classify_validation_scope(
        event_name=event,
        ref_name=ref_name,
        docs_only=docs_only,
        paths=paths,
    )

    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        for key in ("windows_needed", "ui_smoke_needed", "frontend_needed", "force_full"):
            output.write(f"{key}={str(result[key]).lower()}\n")

    print(
        f"Windows required: {result['windows_needed']}; "
        f"UI smoke required: {result['ui_smoke_needed']}; "
        f"Frontend required: {result['frontend_needed']}; "
        f"force full: {result['force_full']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Classify changed repository paths for CI validation job gating."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Iterable

try:
    from scripts.ci_classify_windows_scope import (
        WINDOWS_FILES as WINDOWS_FILES,
        classify_windows_scope,
        needs_windows as needs_windows,
    )
except ImportError:  # pragma: no cover - direct script execution
    from ci_classify_windows_scope import (  # type: ignore[no-redef]
        WINDOWS_FILES as WINDOWS_FILES,
        classify_windows_scope,
        needs_windows as needs_windows,
    )

# Positive trigger rules audited against the frontend build gate and
# scripts/ui_smoke_walkthrough.py. Windows companion rules live in
# scripts/ci_classify_windows_scope.py so frontend/UI smoke rule edits do not
# trigger Windows builds.
# Missing or empty diff info safely falls back to running all checks.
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

# Shadow/observation-only candidate trigger rules for verify-python (Ruff +
# 4-shard unittest discovery). Active CI in .github/workflows/ci.yml keeps the
# full main check scope until reproducible multi-scenario GitHub Actions
# evidence proves both speedup and zero coverage loss.
# Keep hub/web/, adapters/*/ui/, release.yml, and windows-companion.yml inside
# Python scope because Python tests (test_native_entry.py + hub_bridge.cjs,
# test_hub_server.py, test_nvr_backend.py, test_release_command.py,
# test_ci_classify_scope.py) directly read or mount those files.
PYTHON_FILES = frozenset(
    {
        ".gitattributes",
        ".github/release-signing.pub",
        ".github/requirements-lint.txt",
        ".github/workflows/ci.yml",
        ".github/workflows/release.yml",
        ".github/workflows/windows-companion.yml",
        "COPYING.md",
        "LICENSE",
        "install.sh",
        "ruff.toml",
        "upstreams.lock.json",
    }
)

PYTHON_DIRS = (
    "adapters/",
    "companion/",
    "hub/",
    "plugin_sdk/",
    "scripts/",
    "tests/",
)

# Positive trigger rules for verify-e2e (root-to-www-data Unix socket proxy
# isolation, Plugin SDK archive build/verify, offline catalog build/verify,
# deploy.sh install/repair, and installed pcbackup E2E).
# Committed UI bundles (hub/web/ and adapters/*/ui/) stay inside E2E scope so
# catalog and bundle packaging checks continue to run without refactoring.
E2E_FILES = frozenset(
    {
        ".gitattributes",
        ".github/release-signing.pub",
        ".github/workflows/ci.yml",
        "COPYING.md",
        "LICENSE",
        "scripts/build_catalog.py",
        "scripts/build_nvr_engine.py",
        "scripts/build_plugin_sdk.py",
        "scripts/ci_classify_scope.py",
        "scripts/deploy.sh",
        "scripts/e2e_installed_pcbackup.py",
        "scripts/prepare_catalog_branch.py",
        "scripts/stage_songloft.py",
        "scripts/verify_release.py",
        "tests/_helpers.py",
        "tests/_pcbackup_tls.py",
        "tests/test_devicemanager_backend.py",
        "tests/test_hub_server.py",
        "upstreams.lock.json",
    }
)

E2E_DIRS = (
    "hub/",
    "adapters/",
    "companion/",
    "plugin_sdk/",
    "assets/icons/",
)


def _matches_adapter_subdir(path: str, subdirs: tuple[str, ...]) -> bool:
    parts = path.split("/")
    return len(parts) >= 4 and parts[0] == "adapters" and bool(parts[1]) and parts[2] in subdirs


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


def needs_python(path: str) -> bool:
    if path in PYTHON_FILES:
        return True
    return path.startswith(PYTHON_DIRS)


def needs_e2e(path: str) -> bool:
    if path in E2E_FILES:
        return True
    return path.startswith(E2E_DIRS)


def classify_validation_scope(
    *,
    event_name: str,
    ref_name: str,
    docs_only: bool,
    paths: Iterable[str] | None,
) -> dict[str, bool]:
    path_list = None if paths is None else [p for p in paths if p]
    win_scope = classify_windows_scope(
        event_name=event_name,
        ref_name=ref_name,
        docs_only=docs_only,
        paths=path_list,
    )
    force_full = win_scope["force_full"]
    windows_needed = win_scope["windows_needed"]
    is_main_push = event_name == "push" and ref_name == "refs/heads/main"

    if force_full:
        python_needed = True
        e2e_needed = True
        ui_smoke_needed = True
        frontend_needed = True
    elif docs_only:
        python_needed = False
        e2e_needed = False
        ui_smoke_needed = False
        frontend_needed = False
    elif path_list is None or not path_list:
        python_needed = True
        e2e_needed = True
        ui_smoke_needed = True
        frontend_needed = True
    else:
        python_needed = any(needs_python(path) for path in path_list)
        e2e_needed = any(needs_e2e(path) for path in path_list)
        ui_smoke_needed = any(needs_ui_smoke(path) for path in path_list)
        frontend_needed = any(needs_frontend(path) for path in path_list)

    if is_main_push:
        python_needed = True
        e2e_needed = True
        ui_smoke_needed = True
        frontend_needed = True

    return {
        "windows_needed": windows_needed,
        "python_needed": python_needed,
        "e2e_needed": e2e_needed,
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
        for key in (
            "windows_needed",
            "python_needed",
            "e2e_needed",
            "ui_smoke_needed",
            "frontend_needed",
            "force_full",
        ):
            output.write(f"{key}={str(result[key]).lower()}\n")

    print(
        f"Windows required: {result['windows_needed']}; "
        f"Python required (shadow): {result['python_needed']}; "
        f"E2E required (shadow): {result['e2e_needed']}; "
        f"UI smoke required: {result['ui_smoke_needed']}; "
        f"Frontend required: {result['frontend_needed']}; "
        f"force full: {result['force_full']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

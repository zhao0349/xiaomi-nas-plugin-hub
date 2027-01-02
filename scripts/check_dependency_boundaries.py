#!/usr/bin/env python3
"""R0/R1 dependency-direction CI gate for shared/plugin_runtime and adapter boundaries."""

from __future__ import annotations

import ast
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

# Explicit R1 allowlist of verified shared runtime modules that plugins may
# vendor and import. Hub-private modules (e.g. hub/lan_auth.py, hub/server.py,
# hub/installer.py) must never appear here.
SHARED_PLUGIN_RUNTIME_ALLOWLIST: frozenset[str] = frozenset(
    {
        "shared/plugin_runtime/download_bridge.py",
        "shared/plugin_runtime/download_labels.py",
        "shared/plugin_runtime/file_safety.py",
        "shared/plugin_runtime/http_delivery.py",
        "shared/plugin_runtime/log_utils.py",
        "shared/plugin_runtime/media_relay.py",
        "shared/plugin_runtime/notification_reporter.py",
        "shared/plugin_runtime/operations.py",
        "shared/plugin_runtime/root_approval.py",
        "shared/plugin_runtime/sandbox.py",
        "shared/plugin_runtime/security.py",
        "shared/plugin_runtime/zero_trust_handler.py",
        "shared/plugin_runtime/zero_trust_server.py",
    }
)

HUB_ONLY_AUTH_SYMBOLS: frozenset[str] = frozenset(
    {
        "LoginRateLimiter",
        "BoundedRevocationStore",
        "LanAuthManager",
    }
)


def _iter_imported_modules(tree: ast.AST) -> list[tuple[int, str, list[str]]]:
    edges: list[tuple[int, str, list[str]]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                edges.append((node.lineno, alias.name, []))
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            edges.append((node.lineno, node.module, [alias.name for alias in node.names]))
    return edges


def check_repository(repo_root: Path = REPO_ROOT) -> list[str]:
    errors: list[str] = []
    runtime_dir = repo_root / "shared" / "plugin_runtime"
    if not runtime_dir.is_dir():
        return ["Missing shared/plugin_runtime directory"]

    # 1. Verify shared/plugin_runtime/ matches the explicit allowlist exactly
    #    and has zero imports back into hub.* or adapters.*.
    actual_runtime_files = {
        p.relative_to(repo_root).as_posix()
        for p in runtime_dir.glob("*.py")
        if p.name != "__init__.py"
    }
    missing = sorted(SHARED_PLUGIN_RUNTIME_ALLOWLIST - actual_runtime_files)
    extra = sorted(actual_runtime_files - SHARED_PLUGIN_RUNTIME_ALLOWLIST)
    if missing:
        errors.append(f"Allowlisted shared/plugin_runtime modules missing on disk: {missing}")
    if extra:
        errors.append(f"Unregistered shared/plugin_runtime modules not in allowlist: {extra}")

    for rel_path in sorted(actual_runtime_files):
        full_path = repo_root / rel_path
        src = full_path.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=rel_path)
        for lineno, mod, _names in _iter_imported_modules(tree):
            top = mod.split(".", 1)[0]
            if top in {"hub", "adapters"}:
                errors.append(
                    f"{rel_path}:{lineno}: shared/plugin_runtime must not import {mod!r}"
                )
        for forbidden in sorted(HUB_ONLY_AUTH_SYMBOLS):
            if forbidden in src:
                # Allow docstring mention in security.py explaining where they moved.
                for node in ast.walk(tree):
                    if isinstance(node, (ast.ClassDef, ast.FunctionDef)) and node.name == forbidden:
                        errors.append(
                            f"{rel_path}:{node.lineno}: Hub-only auth class {forbidden!r} must not live in shared/plugin_runtime"
                        )

    # 2. Verify all adapters/*/spec.json vendorModules reference only allowlisted
    #    shared/plugin_runtime/*.py or legacy hub/services/*.py (zero Hub-private hub/*.py).
    adapters_dir = repo_root / "adapters"
    for spec_path in sorted(adapters_dir.glob("*/spec.json")):
        rel_spec = spec_path.relative_to(repo_root).as_posix()
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
        vendor_modules = spec.get("vendorModules") or []
        for entry in vendor_modules:
            if entry in SHARED_PLUGIN_RUNTIME_ALLOWLIST:
                continue
            if entry.startswith("hub/services/") and entry.endswith(".py"):
                continue
            errors.append(
                f"{rel_spec}: disallowed vendorModules entry {entry!r} "
                f"(must be in SHARED_PLUGIN_RUNTIME_ALLOWLIST or legacy hub/services/*.py)"
            )

    # 3. Verify adapters/*/runtime/**/*.py never import Hub-private hub.* modules.
    for py_path in sorted(adapters_dir.glob("*/runtime/**/*.py")):
        rel_py = py_path.relative_to(repo_root).as_posix()
        tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=rel_py)
        for lineno, mod, _names in _iter_imported_modules(tree):
            if mod == "hub" or (mod.startswith("hub.") and not mod.startswith("hub.services.")):
                errors.append(
                    f"{rel_py}:{lineno}: adapter runtime must not import Hub-private module {mod!r}"
                )
            if mod.startswith("shared.plugin_runtime."):
                sub = mod.split(".")[2]
                expected_file = f"shared/plugin_runtime/{sub}.py"
                if expected_file not in SHARED_PLUGIN_RUNTIME_ALLOWLIST:
                    errors.append(
                        f"{rel_py}:{lineno}: adapter runtime imports unallowlisted module {mod!r}"
                    )

    return errors


def main() -> int:
    errors = check_repository(REPO_ROOT)
    if errors:
        for err in errors:
            print(f"DEPENDENCY BOUNDARY VIOLATION: {err}", file=sys.stderr)
        return 1
    print(
        f"Dependency boundary gate passed: {len(SHARED_PLUGIN_RUNTIME_ALLOWLIST)} "
        "allowlisted shared/plugin_runtime modules verified."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

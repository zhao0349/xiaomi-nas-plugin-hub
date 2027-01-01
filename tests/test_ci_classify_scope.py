"""Unit tests for CI path classification (UI smoke, frontend build gate, Windows E2E)."""

from __future__ import annotations

import ast
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts.ci_classify_scope import (
    classify_validation_scope,
    needs_frontend,
    needs_ui_smoke,
    needs_windows,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


class CiClassifyScopeTest(unittest.TestCase):
    def test_non_ui_backend_and_tooling_paths_skip_ui_smoke_and_frontend(self) -> None:
        non_ui_paths = (
            "hub/cli.py",
            "hub/services/xiaomi_auth.py",
            "hub/services/xiaomi_crypto.py",
            "hub/services/xiaomi_e2ee.py",
            "adapters/pcbackup/spec.json",
            "adapters/dockerctl/runtime/server.py",
            "adapters/nvr/runtime/ui/helper.py",
            "adapters/hub-restore/boot-restore.sh",
            "adapters/hub-store/native-api.cgi",
            "adapters/songloft/runtime/backend/app.py",
            "adapters/micloudbackup/runtime/backend/app.py",
            "companion/pcbackup/app.py",
            "plugin_sdk/VERSION",
            "tests/test_hub_server.py",
            "scripts/build_catalog.py",
        )
        for path in non_ui_paths:
            with self.subTest(path=path):
                self.assertFalse(needs_ui_smoke(path), f"Expected {path} not to trigger UI smoke")
                self.assertFalse(needs_frontend(path), f"Expected {path} not to trigger frontend")

        scope = classify_validation_scope(
            event_name="pull_request",
            ref_name="refs/pull/999/merge",
            docs_only=False,
            paths=non_ui_paths,
        )
        self.assertFalse(scope["ui_smoke_needed"])
        self.assertFalse(scope["frontend_needed"])
        self.assertFalse(scope["force_full"])
        # Shared hub core / pcbackup spec / companion still trigger Windows validation as before.
        self.assertTrue(scope["windows_needed"])

    def test_ui_and_frontend_paths_trigger_expected_classifiers(self) -> None:
        both_paths = (
            "frontend/src/App.tsx",
            "hub/web/index.html",
            "hub/web/assets/hub-store.js",
            "adapters/nvr/ui/index.html",
            "adapters/devicemanager/ui/styles.css",
            "adapters/micloudbackup/ui/styles.css",
            "adapters/motrix/assets/motrix.png",
            "adapters/qbittorrent/licenses/qbittorrent-tray.svg",
            "assets/icons/pluginhub.png",
            "package.json",
            "package-lock.json",
            ".nvmrc",
            "tsconfig.json",
            "vite.config.mts",
            ".github/workflows/ci.yml",
            "scripts/ci_classify_scope.py",
        )
        for path in both_paths:
            with self.subTest(path=path):
                self.assertTrue(needs_ui_smoke(path), f"Expected {path} to trigger UI smoke")
                self.assertTrue(needs_frontend(path), f"Expected {path} to trigger frontend")

    def test_vite_plugin_brand_icon_sources_stay_covered(self) -> None:
        vite_text = (REPO_ROOT / "vite.config.mts").read_text(encoding="utf-8")
        block = re.search(
            r"const PLUGIN_BRAND_ICONS\s*:\s*Record<string,\s*string>\s*=\s*\{(.*?)\};",
            vite_text,
            flags=re.S,
        )
        self.assertIsNotNone(block, "Could not locate PLUGIN_BRAND_ICONS in vite.config.mts")
        assert block is not None
        icon_paths = re.findall(r'["\']([^"\']+\.(?:svg|png))["\']', block.group(1))
        self.assertGreaterEqual(len(icon_paths), 11)
        for path in icon_paths:
            with self.subTest(icon_source=path):
                self.assertTrue(
                    needs_frontend(path),
                    f"Vite brand icon source {path} must trigger frontend_needed",
                )
                self.assertTrue(
                    needs_ui_smoke(path),
                    f"Vite brand icon source {path} must trigger ui_smoke_needed",
                )

    def test_offline_ui_backends_and_walkthrough_paths_trigger_ui_smoke_without_frontend(self) -> None:
        ui_smoke_only_paths = (
            "hub/server.py",
            "hub/http_delivery.py",
            "hub/web_apps.py",
            "hub/webapp_proxy.py",
            "hub/diagnostics_v2.py",
            "hub/installer.py",
            "hub/services/dockerctl_service.py",
            "hub/services/pcbackup_service.py",
            "hub/services/nvr_service.py",
            "adapters/devicemanager/runtime/server.py",
            "adapters/devicemanager/assets/devicemanager.png",
            "adapters/nvr/assets/nvr.png",
            "scripts/ui_smoke_walkthrough.py",
            "scripts/check_picker_interactions.py",
            "scripts/chromium_cdp.py",
            "tests/webapp_shell_copy.html",
        )
        for path in ui_smoke_only_paths:
            with self.subTest(path=path):
                self.assertTrue(needs_ui_smoke(path), f"Expected {path} to trigger UI smoke")
                self.assertFalse(needs_frontend(path), f"Expected {path} not to trigger frontend")

    def test_ui_smoke_walkthrough_direct_hub_imports_trigger_ui_smoke(self) -> None:
        walkthrough = REPO_ROOT / "scripts" / "ui_smoke_walkthrough.py"
        tree = ast.parse(walkthrough.read_text(encoding="utf-8"))
        hub_modules: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("hub."):
                rel = Path(*node.module.split(".")).with_suffix(".py").as_posix()
                if (REPO_ROOT / rel).is_file():
                    hub_modules.add(rel)
        self.assertTrue(hub_modules, "Expected direct hub.* imports in scripts/ui_smoke_walkthrough.py")
        for path in sorted(hub_modules):
            with self.subTest(hub_module=path):
                self.assertTrue(
                    needs_ui_smoke(path),
                    f"Direct UI smoke backend import {path} must trigger ui_smoke_needed",
                )

    def test_frontend_only_paths_trigger_frontend_without_ui_smoke(self) -> None:
        frontend_only_paths = (
            "tests/test_frontend_build_gate.py",
            "eslint.config.mjs",
            "eslint.config.js",
            "eslint.config.cjs",
            "adapters/songloft/ui/index.html",
            "adapters/micloudbackup/ui/index.html",
        )
        for path in frontend_only_paths:
            with self.subTest(path=path):
                self.assertTrue(needs_frontend(path), f"Expected {path} to trigger frontend")
                self.assertFalse(needs_ui_smoke(path), f"Expected {path} not to trigger UI smoke")

        self.assertFalse(needs_frontend("docs/eslint.config.md"))
        self.assertFalse(needs_ui_smoke("adapters/songloft/assets/songloft.png"))
        self.assertFalse(needs_ui_smoke("adapters/micloudbackup/assets/micloudbackup.png"))

    def test_windows_classifier_narrowed_hub_allowlist_and_safety_files(self) -> None:
        should_trigger = (
            "companion/pcbackup/app.py",
            "companion/pcbackup/requirements-build.txt",
            "adapters/pcbackup/spec.json",
            "hub/tls.py",
            "hub/signing.py",
            "hub/security.py",
            "hub/native_entry.py",
            "hub/services/__init__.py",
            "hub/services/pcbackup_service.py",
            "hub/VERSION",
            "hub/official-release-key.sha256",
            "tests/test_pcbackup_companion.py",
            "tests/_pcbackup_tls.py",
            "tests/test_release_command.py",
            "scripts/download_plugin_sdk.py",
            "COPYING.md",
            ".github/workflows/windows-companion.yml",
            "scripts/ci_classify_scope.py",
        )
        for path in should_trigger:
            with self.subTest(trigger=path):
                self.assertTrue(needs_windows(path), f"Expected {path} to trigger Windows CI")

        should_skip = (
            "adapters/pcbackup/ui/index.html",
            "adapters/pcbackup/ui/styles.css",
            "hub/server.py",
            "hub/installer.py",
            "hub/diagnostics_v2.py",
            "hub/notifications.py",
            "hub/cli.py",
            "hub/web/index.html",
            "hub/services/xiaomi_crypto.py",
            "hub/services/cloudsync_service.py",
            "tests/test_pcbackup_backend.py",
            "tests/_helpers.py",
            ".github/workflows/ci.yml",
        )
        for path in should_skip:
            with self.subTest(skip=path):
                self.assertFalse(needs_windows(path), f"Expected {path} not to trigger Windows CI")

    def test_windows_entrypoints_hub_import_closure_triggers_windows(self) -> None:
        def _resolve_hub_module(module_name: str) -> Path | None:
            if not module_name.startswith("hub."):
                return None
            parts = module_name.split(".")
            py_path = REPO_ROOT.joinpath(*parts).with_suffix(".py")
            if py_path.is_file():
                return py_path
            init_path = REPO_ROOT.joinpath(*parts, "__init__.py")
            if init_path.is_file():
                return init_path
            return None

        def _top_level_imports(file_path: Path) -> set[str]:
            tree = ast.parse(file_path.read_text(encoding="utf-8"))
            pkg = list(file_path.relative_to(REPO_ROOT).with_suffix("").parts)[:-1]
            mods: set[str] = set()
            for node in tree.body:
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        mods.add(alias.name)
                elif isinstance(node, ast.ImportFrom):
                    if node.level > 0:
                        base = pkg[: len(pkg) - (node.level - 1)]
                        if node.module:
                            mods.add(".".join(base + node.module.split(".")))
                        else:
                            for alias in node.names:
                                mods.add(".".join(base + [alias.name]))
                    elif node.module:
                        mods.add(node.module)
                        for alias in node.names:
                            mods.add(f"{node.module}.{alias.name}")
            return mods

        entrypoints = (
            REPO_ROOT / "tests" / "_pcbackup_tls.py",
            REPO_ROOT / "tests" / "test_pcbackup_companion.py",
            REPO_ROOT / "scripts" / "build_pcbackup_companion.py",
            REPO_ROOT / "scripts" / "verify_pcbackup_companion.py",
            REPO_ROOT / "scripts" / "e2e_pcbackup_windows_exe.py",
        )
        seen: set[Path] = set()
        stack: list[Path] = list(entrypoints)
        while stack:
            current = stack.pop()
            if current in seen or not current.is_file():
                continue
            seen.add(current)
            for mod in _top_level_imports(current):
                target = _resolve_hub_module(mod)
                if target is not None and target not in seen:
                    stack.append(target)

        # tests/test_release_command.py only executes the OpenSSL parity check on Windows.
        release_test = REPO_ROOT / "tests" / "test_release_command.py"
        for mod in _top_level_imports(release_test):
            target = _resolve_hub_module(mod)
            if target is not None:
                seen.add(target)

        hub_closure = sorted(
            path.relative_to(REPO_ROOT).as_posix()
            for path in seen
            if path.relative_to(REPO_ROOT).parts[0] == "hub"
        )
        self.assertTrue(hub_closure, "Expected non-empty hub.* import closure for Windows entrypoints")
        self.assertNotIn("hub/server.py", hub_closure)
        self.assertNotIn("hub/installer.py", hub_closure)
        for rel in hub_closure:
            with self.subTest(hub_module=rel):
                self.assertTrue(
                    needs_windows(rel),
                    f"Windows entrypoint hub closure module {rel} must trigger windows_needed",
                )

    def test_main_push_forces_ui_smoke_and_frontend_without_changing_windows(self) -> None:
        scope = classify_validation_scope(
            event_name="push",
            ref_name="refs/heads/main",
            docs_only=False,
            paths=("hub/services/xiaomi_crypto.py",),
        )
        self.assertTrue(scope["ui_smoke_needed"])
        self.assertTrue(scope["frontend_needed"])
        self.assertFalse(scope["windows_needed"])
        self.assertFalse(scope["force_full"])

    def test_force_full_events_and_missing_diff_fallbacks(self) -> None:
        for event_name, ref_name in (
            ("workflow_dispatch", "refs/heads/feature"),
            ("merge_group", "refs/heads/gh-readonly-queue/main/pr-1"),
            ("push", "refs/tags/v1.6.2"),
        ):
            with self.subTest(event=event_name, ref=ref_name):
                scope = classify_validation_scope(
                    event_name=event_name,
                    ref_name=ref_name,
                    docs_only=True,
                    paths=(),
                )
                self.assertEqual(
                    scope,
                    {
                        "windows_needed": True,
                        "ui_smoke_needed": True,
                        "frontend_needed": True,
                        "force_full": True,
                    },
                )

        for missing_paths in (None, ()):
            with self.subTest(paths=missing_paths):
                scope = classify_validation_scope(
                    event_name="pull_request",
                    ref_name="refs/pull/1/merge",
                    docs_only=False,
                    paths=missing_paths,
                )
                self.assertEqual(
                    scope,
                    {
                        "windows_needed": True,
                        "ui_smoke_needed": True,
                        "frontend_needed": True,
                        "force_full": False,
                    },
                )

        docs_pr = classify_validation_scope(
            event_name="pull_request",
            ref_name="refs/pull/1/merge",
            docs_only=True,
            paths=(),
        )
        self.assertEqual(
            docs_pr,
            {
                "windows_needed": False,
                "ui_smoke_needed": False,
                "frontend_needed": False,
                "force_full": False,
            },
        )

    def test_cli_writes_github_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            (tmp_dir / "non-doc-paths").write_bytes(
                b"hub/services/xiaomi_crypto.py\0adapters/pcbackup/spec.json\0"
            )
            github_output = tmp_dir / "github_output.txt"
            env = {
                **os.environ,
                "EVENT_NAME": "pull_request",
                "REF_NAME": "refs/pull/42/merge",
                "DOCS_ONLY": "false",
                "RUNNER_TEMP": str(tmp_dir),
                "GITHUB_OUTPUT": str(github_output),
            }
            proc = subprocess.run(
                [sys.executable, str(REPO_ROOT / "scripts" / "ci_classify_scope.py")],
                cwd=REPO_ROOT,
                env=env,
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertIn("Frontend required: False", proc.stdout)
            outputs = dict(
                line.split("=", 1)
                for line in github_output.read_text(encoding="utf-8").splitlines()
                if "=" in line
            )
            self.assertEqual(
                outputs,
                {
                    "windows_needed": "true",
                    "ui_smoke_needed": "false",
                    "frontend_needed": "false",
                    "force_full": "false",
                },
            )

    def test_skip_frontend_build_gate_env_gates_only_node_tests(self) -> None:
        from tests.test_frontend_build_gate import _skip_frontend_build_gate

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SKIP_FRONTEND_BUILD_GATE", None)
            self.assertFalse(_skip_frontend_build_gate())

        for val in ("1", "true", "TRUE", "yes"):
            with mock.patch.dict(os.environ, {"SKIP_FRONTEND_BUILD_GATE": val}, clear=False):
                self.assertTrue(_skip_frontend_build_gate())

        for val in ("0", "false", ""):
            with mock.patch.dict(os.environ, {"SKIP_FRONTEND_BUILD_GATE": val}, clear=False):
                self.assertFalse(_skip_frontend_build_gate())

    def test_ci_workflow_wires_shard1_static_frontend_checks_when_frontend_skipped(self) -> None:
        ci_text = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertIn('SKIP_FRONTEND_BUILD_GATE: "1"', ci_text)
        self.assertIn("needs.changes.outputs.frontend_needed == 'false'", ci_text)
        self.assertIn("needs.changes.outputs.frontend_needed != 'false'", ci_text)
        self.assertIn("python3 -X utf8 -m unittest -v tests.test_frontend_build_gate", ci_text)
        self.assertNotIn("windows-companion-e2e:", ci_text)
        # Preserve #407 treeless checkout, shard-1 Ruff install/cache, and Noto CJK font cache fallback.
        self.assertIn("filter: blob:none", ci_text)
        self.assertIn(".github/requirements-lint.txt", ci_text)
        self.assertIn("fonts-noto-cjk-${{ runner.os }}-${{ runner.arch }}-v1", ci_text)
        self.assertIn("fc-cache -f", ci_text)

    def test_windows_companion_workflow_split_and_caching(self) -> None:
        win_wf = (REPO_ROOT / ".github" / "workflows" / "windows-companion.yml").read_text(encoding="utf-8")
        self.assertIn("name: Windows Companion PyInstaller Build & .exe E2E", win_wf)
        self.assertIn("pull_request: {}", win_wf)
        self.assertIn("workflow_dispatch: {}", win_wf)
        self.assertNotIn("\n    paths:", win_wf)
        self.assertNotIn("\n    paths-ignore:", win_wf)
        self.assertIn("python3 scripts/ci_classify_scope.py", win_wf)
        self.assertIn("filter: blob:none", win_wf)
        self.assertIn("actions/cache@", win_wf)
        self.assertIn("companion-venv", win_wf)
        self.assertIn("hashFiles('companion/pcbackup/requirements-build.txt')", win_wf)
        self.assertIn("-m unittest tests/test_pcbackup_companion.py -v", win_wf)
        self.assertNotIn("tests/test_pcbackup_companion.py tests/test_pcbackup_backend.py", win_wf)
        self.assertIn(
            "tests.test_release_command.ReleaseCommandTest.test_signing_openssl_discovery_parity_with_sdk_downloader",
            win_wf,
        )
        self.assertIn("scripts/build_pcbackup_companion.py", win_wf)
        self.assertIn("scripts/e2e_pcbackup_windows_exe.py", win_wf)


if __name__ == "__main__":
    unittest.main()

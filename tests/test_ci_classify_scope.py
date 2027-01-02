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
    needs_e2e,
    needs_frontend,
    needs_python,
    needs_ui_smoke,
    needs_windows,
)
from scripts.ci_classify_windows_scope import classify_windows_scope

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
        self.assertTrue(scope["python_needed"])
        self.assertTrue(scope["e2e_needed"])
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
            "adapters/motrix/assets/motrix.png",
            "adapters/qbittorrent/licenses/qbittorrent-tray.svg",
            "assets/icons/pluginhub.png",
            "package.json",
            "package-lock.json",
            ".nvmrc",
            "tsconfig.json",
            "vite.config.mts",
            ".github/workflows/ci.yml",
            "scripts/chromium_cdp.py",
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
            "scripts/check_picker_interactions.py",
            "eslint.config.mjs",
            "eslint.config.js",
            "eslint.config.cjs",
            "adapters/songloft/ui/index.html",
            "adapters/micloudbackup/ui/index.html",
            "adapters/micloudbackup/ui/styles.css",
            "frontend/src/workbenches/micloudbackup/BatchManageTasksModal.tsx",
            "frontend/src/workbenches/songloft/AccountPanel.tsx",
            "frontend/src/workbenches/MiCloudBackupWorkbench.tsx",
            "frontend/src/workbenches/SongloftWorkbench.tsx",
            "frontend/src/lib/formatBytes.test.ts",
            "frontend/src/components/AdaptivePicker.test.tsx",
        )
        for path in frontend_only_paths:
            with self.subTest(path=path):
                self.assertTrue(needs_frontend(path), f"Expected {path} to trigger frontend")
                self.assertFalse(needs_ui_smoke(path), f"Expected {path} not to trigger UI smoke")

        self.assertFalse(needs_frontend("docs/eslint.config.md"))
        self.assertFalse(needs_ui_smoke("adapters/songloft/assets/songloft.png"))
        self.assertFalse(needs_ui_smoke("adapters/micloudbackup/assets/micloudbackup.png"))

    def test_python_and_e2e_shadow_path_classification_rules(self) -> None:
        # Pure frontend source and Node/Vite/ESLint config have shadow
        # python_needed=False and e2e_needed=False while keeping main's
        # existing frontend_needed and ui_smoke_needed semantics intact.
        pure_frontend_and_node_paths = (
            "frontend/src/App.tsx",
            "frontend/src/lib/formatBytes.test.ts",
            ".nvmrc",
            "package.json",
            "package-lock.json",
            "tsconfig.json",
            "vite.config.mts",
            "eslint.config.mjs",
        )
        for path in pure_frontend_and_node_paths:
            with self.subTest(pure_frontend=path):
                self.assertTrue(needs_frontend(path))
                self.assertFalse(needs_python(path))
                self.assertFalse(needs_e2e(path))

        # Workflows directly inspected by Python unit tests must stay inside
        # python_needed (test_release_command.py reads release.yml;
        # test_ci_classify_scope.py reads windows-companion.yml).
        workflow_tested_by_python = (
            ".github/workflows/release.yml",
            ".github/workflows/windows-companion.yml",
        )
        for path in workflow_tested_by_python:
            with self.subTest(tested_workflow=path):
                self.assertTrue(needs_python(path))
                self.assertFalse(needs_e2e(path))

        non_ci_workflow_paths = (
            ".github/workflows/codeql.yml",
            ".github/workflows/dependabot-merge.yml",
            ".github/dependabot.yml",
            ".cnb.yml",
        )
        for path in non_ci_workflow_paths:
            with self.subTest(non_ci_workflow=path):
                self.assertFalse(needs_python(path))
                self.assertFalse(needs_e2e(path))
                self.assertFalse(needs_ui_smoke(path))
                self.assertFalse(needs_frontend(path))

        # Committed UI bundles stay inside python_needed (test_native_entry.py +
        # hub_bridge.cjs, test_hub_server.py, and test_nvr_backend.py read or
        # mount them), as well as verify-frontend, verify-e2e, and (for mounted
        # plugins) verify-ui-smoke.
        mounted_bundle_paths = (
            "hub/web/index.html",
            "hub/web/app.js",
            "hub/web/navigation.js",
            "hub/web/assets/hub-store.js",
            "hub/web/styles.css",
            "adapters/nvr/ui/index.html",
            "adapters/devicemanager/ui/styles.css",
        )
        for path in mounted_bundle_paths:
            with self.subTest(mounted_bundle=path):
                self.assertTrue(needs_python(path))
                self.assertTrue(needs_frontend(path))
                self.assertTrue(needs_ui_smoke(path))
                self.assertTrue(needs_e2e(path))

        unmounted_bundle_paths = (
            "adapters/songloft/ui/index.html",
            "adapters/micloudbackup/ui/index.html",
            "adapters/micloudbackup/ui/styles.css",
        )
        for path in unmounted_bundle_paths:
            with self.subTest(unmounted_bundle=path):
                self.assertTrue(needs_python(path))
                self.assertTrue(needs_frontend(path))
                self.assertFalse(needs_ui_smoke(path))
                self.assertTrue(needs_e2e(path))

        # Standalone Python tests and lint config trigger python_needed without e2e_needed.
        python_only_paths = (
            "tests/test_ci_classify_scope.py",
            "tests/test_pcbackup_backend.py",
            "tests/test_docs_hygiene.py",
            "ruff.toml",
            ".github/requirements-lint.txt",
            "install.sh",
            "scripts/check_docs_hygiene.py",
            "scripts/check_picker_interactions.py",
        )
        for path in python_only_paths:
            with self.subTest(python_only=path):
                self.assertTrue(needs_python(path))
                self.assertFalse(needs_e2e(path))

        # Backend Python, plugin_sdk/, companion/, E2E scripts/tests, and CI workflow
        # trigger both python_needed and e2e_needed.
        python_and_e2e_paths = (
            "hub/server.py",
            "hub/cli.py",
            "hub/services/xiaomi_crypto.py",
            "adapters/pcbackup/spec.json",
            "adapters/dockerctl/runtime/server.py",
            "adapters/nvr/runtime/ui/helper.py",
            "adapters/hub-restore/boot-restore.sh",
            "plugin_sdk/cli.py",
            "plugin_sdk/VERSION",
            "companion/pcbackup/app.py",
            "companion/pcbackup/requirements-build.txt",
            "scripts/build_catalog.py",
            "scripts/build_plugin_sdk.py",
            "scripts/ci_classify_scope.py",
            "scripts/deploy.sh",
            "scripts/e2e_installed_pcbackup.py",
            "scripts/verify_release.py",
            "tests/test_hub_server.py",
            "tests/test_devicemanager_backend.py",
            "tests/_helpers.py",
            ".github/workflows/ci.yml",
            ".github/release-signing.pub",
            "upstreams.lock.json",
            "LICENSE",
            "COPYING.md",
        )
        for path in python_and_e2e_paths:
            with self.subTest(python_and_e2e=path):
                self.assertTrue(needs_python(path), f"Expected {path} to trigger python_needed")
                self.assertTrue(needs_e2e(path), f"Expected {path} to trigger e2e_needed")

        # Pure frontend PR scope check (keeps main's ui_smoke_needed=True).
        frontend_pr = classify_validation_scope(
            event_name="pull_request",
            ref_name="refs/pull/101/merge",
            docs_only=False,
            paths=("frontend/src/App.tsx", "package-lock.json"),
        )
        self.assertEqual(
            frontend_pr,
            {
                "windows_needed": False,
                "python_needed": False,
                "e2e_needed": False,
                "ui_smoke_needed": True,
                "frontend_needed": True,
                "force_full": False,
            },
        )

        # Committed UI bundle PR scope check keeps python_needed=True to preserve
        # test_native_entry.py / hub_bridge.cjs / test_hub_server.py / test_nvr_backend.py.
        bundle_pr = classify_validation_scope(
            event_name="pull_request",
            ref_name="refs/pull/102/merge",
            docs_only=False,
            paths=("hub/web/assets/hub-store.js", "adapters/nvr/ui/index.html"),
        )
        self.assertEqual(
            bundle_pr,
            {
                "windows_needed": False,
                "python_needed": True,
                "e2e_needed": True,
                "ui_smoke_needed": True,
                "frontend_needed": True,
                "force_full": False,
            },
        )

    def test_windows_classifier_preserves_hub_scope_and_split_workflow(self) -> None:
        should_trigger = (
            "companion/pcbackup/app.py",
            "companion/pcbackup/requirements-build.txt",
            "adapters/pcbackup/spec.json",
            "hub/server.py",
            "hub/installer.py",
            "hub/signing.py",
            "hub/security.py",
            "hub/services/__init__.py",
            "hub/services/pcbackup_service.py",
            "hub/VERSION",
            "tests/_helpers.py",
            "tests/test_pcbackup_companion.py",
            "tests/_pcbackup_tls.py",
            "tests/test_release_command.py",
            "scripts/download_plugin_sdk.py",
            "COPYING.md",
            ".github/workflows/windows-companion.yml",
            "scripts/ci_classify_windows_scope.py",
        )
        for path in should_trigger:
            with self.subTest(trigger=path):
                self.assertTrue(needs_windows(path), f"Expected {path} to trigger Windows CI")

        should_skip = (
            "adapters/pcbackup/ui/index.html",
            "adapters/pcbackup/ui/styles.css",
            "hub/web/index.html",
            "hub/services/xiaomi_crypto.py",
            "hub/services/cloudsync_service.py",
            "tests/test_pcbackup_backend.py",
            "scripts/ci_classify_scope.py",
            ".github/workflows/ci.yml",
        )
        for path in should_skip:
            with self.subTest(skip=path):
                self.assertFalse(needs_windows(path), f"Expected {path} not to trigger Windows CI")

    def test_windows_scope_cli_writes_github_output_and_fallbacks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            (tmp_dir / "non-doc-paths").write_bytes(b"scripts/ci_classify_scope.py\0hub/web/index.html\0")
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
                [sys.executable, str(REPO_ROOT / "scripts" / "ci_classify_windows_scope.py")],
                cwd=REPO_ROOT,
                env=env,
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertIn("Windows required: False", proc.stdout)
            outputs = dict(
                line.split("=", 1)
                for line in github_output.read_text(encoding="utf-8").splitlines()
                if "=" in line
            )
            self.assertEqual(outputs, {"windows_needed": "false", "force_full": "false"})

            # Editing the standalone Windows classifier triggers Windows CI.
            (tmp_dir / "non-doc-paths").write_bytes(b"scripts/ci_classify_windows_scope.py\0")
            github_output.write_text("", encoding="utf-8")
            subprocess.run(
                [sys.executable, str(REPO_ROOT / "scripts" / "ci_classify_windows_scope.py")],
                cwd=REPO_ROOT,
                env=env,
                check=True,
                capture_output=True,
                text=True,
            )
            trigger_outputs = dict(
                line.split("=", 1)
                for line in github_output.read_text(encoding="utf-8").splitlines()
                if "=" in line
            )
            self.assertEqual(trigger_outputs, {"windows_needed": "true", "force_full": "false"})

            # Missing diff file fails safe to windows_needed=true.
            (tmp_dir / "non-doc-paths").unlink()
            github_output.write_text("", encoding="utf-8")
            subprocess.run(
                [sys.executable, str(REPO_ROOT / "scripts" / "ci_classify_windows_scope.py")],
                cwd=REPO_ROOT,
                env=env,
                check=True,
                capture_output=True,
                text=True,
            )
            fallback_outputs = dict(
                line.split("=", 1)
                for line in github_output.read_text(encoding="utf-8").splitlines()
                if "=" in line
            )
            self.assertEqual(fallback_outputs, {"windows_needed": "true", "force_full": "false"})

        for event_name, ref_name in (
            ("workflow_dispatch", "refs/heads/feature"),
            ("merge_group", "refs/heads/gh-readonly-queue/main/pr-1"),
            ("push", "refs/tags/v1.7.0"),
        ):
            self.assertEqual(
                classify_windows_scope(event_name=event_name, ref_name=ref_name, docs_only=True, paths=()),
                {"windows_needed": True, "force_full": True},
            )

    def test_main_push_forces_linux_suites_without_changing_windows(self) -> None:
        scope = classify_validation_scope(
            event_name="push",
            ref_name="refs/heads/main",
            docs_only=False,
            paths=("frontend/src/App.tsx",),
        )
        self.assertTrue(scope["python_needed"])
        self.assertTrue(scope["e2e_needed"])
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
                        "python_needed": True,
                        "e2e_needed": True,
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
                        "python_needed": True,
                        "e2e_needed": True,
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
                "python_needed": False,
                "e2e_needed": False,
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
            self.assertIn("Python required (shadow): True", proc.stdout)
            self.assertIn("E2E required (shadow): True", proc.stdout)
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
                    "python_needed": "true",
                    "e2e_needed": "true",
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
        # Picker checks run in verify-frontend; verify-ui-smoke has no Node/npm setup and gates screenshots.
        self.assertIn("python3 -X utf8 scripts/check_picker_interactions.py", ci_text)
        self.assertIn("--capture-screenshots", ci_text)
        ui_smoke_match = re.search(
            r"^  verify-ui-smoke:\n(.*?)(?=^  \S|\Z)",
            ci_text,
            flags=re.M | re.S,
        )
        self.assertIsNotNone(ui_smoke_match, "Could not locate verify-ui-smoke job in ci.yml")
        assert ui_smoke_match is not None
        ui_smoke_block = ui_smoke_match.group(1)
        self.assertNotIn("actions/setup-node", ui_smoke_block)
        self.assertNotIn("npm ci", ui_smoke_block)
        self.assertIn("--capture-screenshots", ui_smoke_block)
        self.assertIn("workflow_dispatch", ui_smoke_block)
        self.assertIn("refs/heads/main", ui_smoke_block)

        # Active CI keeps the full main check scope until reproducible
        # multi-scenario GitHub Actions evidence proves speedup and zero
        # coverage loss: verify-python and verify-e2e are NOT skipped.
        self.assertNotIn("needs.changes.outputs.python_needed != 'false'", ci_text)
        self.assertNotIn("needs.changes.outputs.e2e_needed != 'false'", ci_text)
        self.assertIn('for job in ("changes", "verify-python", "verify-e2e"):', ci_text)
        self.assertIn("name: Unit Tests, Link Check & Offline Catalog E2E", ci_text)
        self.assertNotIn("\n    paths:", ci_text)
        self.assertNotIn("\n    paths-ignore:", ci_text)

    def test_windows_companion_workflow_split_and_caching(self) -> None:
        win_wf = (REPO_ROOT / ".github" / "workflows" / "windows-companion.yml").read_text(encoding="utf-8")
        self.assertIn("name: Windows Companion PyInstaller Build & .exe E2E", win_wf)
        self.assertIn("pull_request: {}", win_wf)
        self.assertIn("workflow_dispatch: {}", win_wf)
        self.assertNotIn("\n    paths:", win_wf)
        self.assertNotIn("\n    paths-ignore:", win_wf)
        self.assertIn("python3 scripts/ci_classify_windows_scope.py", win_wf)
        self.assertIn("filter: blob:none", win_wf)
        self.assertIn("actions/cache@", win_wf)
        self.assertIn("companion-venv", win_wf)
        self.assertIn("hashFiles('companion/pcbackup/requirements-build.txt')", win_wf)
        self.assertIn("VENV_CACHE_HIT", win_wf)
        self.assertIn("Remove-Item -LiteralPath $venvDir -Recurse -Force", win_wf)
        self.assertIn("-m pip install -r companion/pcbackup/requirements-build.txt", win_wf)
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

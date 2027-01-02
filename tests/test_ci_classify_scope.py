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
            "adapters/115sync/runtime/server.py",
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
            "adapters/dockerctl/runtime/server.py",
            "adapters/dockerctl/runtime/xmhub_dockerctl/backend.py",
            "adapters/pcbackup/runtime/server.py",
            "adapters/pcbackup/runtime/xmhub_pcbackup/backend.py",
            "adapters/webdav/runtime/server.py",
            "adapters/webdav/runtime/xmhub_webdav/http_server.py",
            "adapters/nvr/runtime/server.py",
            "adapters/nvr/runtime/xmhub_nvr/service.py",
            "adapters/devicemanager/runtime/server.py",
            "adapters/devicemanager/assets/devicemanager.png",
            "adapters/nvr/assets/nvr.png",
            "scripts/ui_smoke_session.py",
            "scripts/ui_smoke_walkthrough.py",
            "scripts/ui_smoke/loader.py",
            "scripts/ui_smoke/fixtures.py",
            "tests/webapp_shell_copy.html",
        )
        for path in ui_smoke_only_paths:
            with self.subTest(path=path):
                self.assertTrue(needs_ui_smoke(path), f"Expected {path} to trigger UI smoke")
                self.assertFalse(needs_frontend(path), f"Expected {path} not to trigger frontend")

    def test_ui_smoke_walkthrough_direct_hub_imports_trigger_ui_smoke(self) -> None:
        smoke_files = [
            REPO_ROOT / "scripts" / "ui_smoke_walkthrough.py",
            *sorted((REPO_ROOT / "scripts" / "ui_smoke").glob("*.py")),
        ]
        hub_modules: set[str] = set()
        for smoke_file in smoke_files:
            tree = ast.parse(smoke_file.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("hub."):
                    rel = Path(*node.module.split(".")).with_suffix(".py").as_posix()
                    if (REPO_ROOT / rel).is_file():
                        hub_modules.add(rel)
        self.assertTrue(hub_modules, "Expected direct hub.* imports in UI smoke modules")
        for path in sorted(hub_modules):
            with self.subTest(hub_module=path):
                self.assertTrue(
                    needs_ui_smoke(path),
                    f"Direct UI smoke backend import {path} must trigger ui_smoke_needed",
                )

    def test_frontend_only_paths_trigger_frontend_without_ui_smoke(self) -> None:
        frontend_only_paths = (
            "tests/test_adapter_frontend_tooling.py",
            "tests/test_frontend_build_gate.py",
            "scripts/check_picker_interactions.py",
            "scripts/picker_checks/fixture.tsx",
            "scripts/picker_checks/mobile_checks.py",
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

    def test_adapter_frontend_paths_trigger_frontend_and_ui_smoke_without_new_skips(self) -> None:
        both_paths = (
            "adapters/dockerctl/frontend/DockerWorkbench.tsx",
            "adapters/dockerctl/frontend/styles/docker.css",
            "adapters/dockerctl/frontend/dockerState.test.ts",
            "adapters/nvr/frontend/NvrWorkbench.test.tsx",
            "adapters/115sync/frontend/index.ts",
            "adapters/pcbackup/frontend/PcBackupWorkbench.tsx",
        )
        for path in both_paths:
            with self.subTest(path=path):
                self.assertTrue(needs_frontend(path), f"Expected {path} to trigger frontend")
                self.assertTrue(needs_ui_smoke(path), f"Expected {path} to trigger UI smoke")

        # Existing UI_SMOKE_EXCLUDED_DIRS rules stay intact for songloft and micloudbackup.
        for path in (
            "adapters/songloft/frontend/SongloftWorkbench.tsx",
            "adapters/micloudbackup/frontend/MiCloudBackupWorkbench.tsx",
        ):
            with self.subTest(excluded_ui_smoke=path):
                self.assertTrue(needs_frontend(path), f"Expected {path} to trigger frontend")
                self.assertFalse(needs_ui_smoke(path), f"Expected {path} not to trigger UI smoke")

        # Windows scope keeps existing pcbackup coverage with no new skip logic.
        self.assertTrue(needs_windows("adapters/pcbackup/frontend/PcBackupWorkbench.tsx"))
        self.assertFalse(needs_windows("adapters/dockerctl/frontend/DockerWorkbench.tsx"))

        # Non-adapter-frontend paths must not match.
        for path in (
            "adapters/nvr/runtime/frontend/helper.py",
            "adapters/frontend/App.tsx",
        ):
            with self.subTest(non_matching=path):
                self.assertFalse(needs_frontend(path), f"Expected {path} not to trigger frontend")
                self.assertFalse(needs_ui_smoke(path), f"Expected {path} not to trigger UI smoke")

        scope = classify_validation_scope(
            event_name="pull_request",
            ref_name="refs/pull/457/merge",
            docs_only=False,
            paths=("adapters/dockerctl/frontend/DockerWorkbench.tsx",),
        )
        self.assertEqual(
            scope,
            {
                "windows_needed": False,
                "ui_smoke_needed": True,
                "frontend_needed": True,
                "force_full": False,
            },
        )

    def test_shared_plugin_runtime_and_registered_families_trigger_ci_scopes(self) -> None:
        from scripts.check_refactor_gate import PLUGIN_FAMILY_MEMBERS

        runtime_paths = (
            "shared/plugin_runtime/__init__.py",
            "shared/plugin_runtime/atomic_io.py",
            "shared/plugin_runtime/transport/http.py",
        )
        for path in runtime_paths:
            with self.subTest(runtime_path=path):
                self.assertTrue(needs_ui_smoke(path), f"Expected {path} to trigger UI smoke")
                self.assertTrue(needs_windows(path), f"Expected {path} to trigger Windows CI")
                self.assertFalse(needs_frontend(path), f"Expected {path} not to trigger frontend")

        runtime_scope = classify_validation_scope(
            event_name="pull_request",
            ref_name="refs/pull/453/merge",
            docs_only=False,
            paths=("shared/plugin_runtime/atomic_io.py",),
        )
        self.assertEqual(
            runtime_scope,
            {
                "windows_needed": True,
                "ui_smoke_needed": True,
                "frontend_needed": False,
                "force_full": False,
            },
        )

        self.assertEqual(
            set(PLUGIN_FAMILY_MEMBERS),
            {"cloudsync", "downloader", "xiaomi_account"},
        )
        for family in sorted(PLUGIN_FAMILY_MEMBERS):
            for path in (
                f"shared/plugin_families/{family}/__init__.py",
                f"shared/plugin_families/{family}/engine.py",
                f"shared/plugin_families/{family}/sub/helper.py",
            ):
                with self.subTest(family_path=path):
                    self.assertTrue(needs_ui_smoke(path), f"Expected {path} to trigger UI smoke")
                    self.assertFalse(needs_windows(path), f"Expected {path} not to trigger Windows CI")
                    self.assertFalse(needs_frontend(path), f"Expected {path} not to trigger frontend")

            family_scope = classify_validation_scope(
                event_name="pull_request",
                ref_name="refs/pull/453/merge",
                docs_only=False,
                paths=(f"shared/plugin_families/{family}/engine.py",),
            )
            self.assertEqual(
                family_scope,
                {
                    "windows_needed": False,
                    "ui_smoke_needed": True,
                    "frontend_needed": False,
                    "force_full": False,
                },
            )

        # Unregistered or lookalike shared paths must not spuriously trigger.
        for path in (
            "shared/plugin_families/unknown/engine.py",
            "shared/plugin_families/__init__.py",
            "shared/plugin_runtime_extra/util.py",
            "shared/README.md",
        ):
            with self.subTest(unregistered_shared=path):
                self.assertFalse(needs_ui_smoke(path), f"Expected {path} not to trigger UI smoke")
                self.assertFalse(needs_windows(path), f"Expected {path} not to trigger Windows CI")
                self.assertFalse(needs_frontend(path), f"Expected {path} not to trigger frontend")

        # Verify CLI subprocess outputs for both Linux and Windows classifiers.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            github_output = tmp_dir / "github_output.txt"
            env = {
                **os.environ,
                "EVENT_NAME": "pull_request",
                "REF_NAME": "refs/pull/453/merge",
                "DOCS_ONLY": "false",
                "RUNNER_TEMP": str(tmp_dir),
                "GITHUB_OUTPUT": str(github_output),
            }

            (tmp_dir / "non-doc-paths").write_bytes(b"shared/plugin_runtime/atomic_io.py\0")
            github_output.write_text("", encoding="utf-8")
            subprocess.run(
                [sys.executable, str(REPO_ROOT / "scripts" / "ci_classify_windows_scope.py")],
                cwd=REPO_ROOT,
                env=env,
                check=True,
                capture_output=True,
                text=True,
            )
            win_outputs = dict(
                line.split("=", 1)
                for line in github_output.read_text(encoding="utf-8").splitlines()
                if "=" in line
            )
            self.assertEqual(win_outputs, {"windows_needed": "true", "force_full": "false"})

            (tmp_dir / "non-doc-paths").write_bytes(b"shared/plugin_families/cloudsync/engine.py\0")
            github_output.write_text("", encoding="utf-8")
            subprocess.run(
                [sys.executable, str(REPO_ROOT / "scripts" / "ci_classify_scope.py")],
                cwd=REPO_ROOT,
                env=env,
                check=True,
                capture_output=True,
                text=True,
            )
            linux_outputs = dict(
                line.split("=", 1)
                for line in github_output.read_text(encoding="utf-8").splitlines()
                if "=" in line
            )
            self.assertEqual(
                linux_outputs,
                {
                    "windows_needed": "false",
                    "ui_smoke_needed": "true",
                    "frontend_needed": "false",
                    "force_full": "false",
                },
            )

    def test_windows_classifier_preserves_hub_scope_and_split_workflow(self) -> None:
        should_trigger = (
            "companion/pcbackup/app.py",
            "companion/pcbackup/requirements-build.txt",
            "adapters/pcbackup/spec.json",
            "adapters/pcbackup/runtime/server.py",
            "adapters/pcbackup/runtime/xmhub_pcbackup/backend.py",
            "hub/server.py",
            "hub/installer.py",
            "hub/signing.py",
            "hub/security.py",
            "hub/services/__init__.py",
            "hub/VERSION",
            "tests/_helpers.py",
            "tests/pcbackup/__init__.py",
            "tests/pcbackup/test_companion_concurrency.py",
            "tests/pcbackup/test_companion_sync_e2e.py",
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
            "tests/pcbackup/test_backend_sync_core.py",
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
        from tests.test_frontend_build_gate import _run_picker_interactions, _skip_frontend_build_gate

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SKIP_FRONTEND_BUILD_GATE", None)
            os.environ.pop("RUN_PICKER_INTERACTIONS", None)
            self.assertFalse(_skip_frontend_build_gate())
            self.assertFalse(_run_picker_interactions())

        for val in ("1", "true", "TRUE", "yes"):
            with mock.patch.dict(
                os.environ,
                {"SKIP_FRONTEND_BUILD_GATE": val, "RUN_PICKER_INTERACTIONS": val},
                clear=False,
            ):
                self.assertTrue(_skip_frontend_build_gate())
                self.assertTrue(_run_picker_interactions())

        for val in ("0", "false", ""):
            with mock.patch.dict(
                os.environ,
                {"SKIP_FRONTEND_BUILD_GATE": val, "RUN_PICKER_INTERACTIONS": val},
                clear=False,
            ):
                self.assertFalse(_skip_frontend_build_gate())
                self.assertFalse(_run_picker_interactions())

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
        # Picker checks run in verify-frontend (either directly or concurrently via RUN_PICKER_INTERACTIONS=1);
        # verify-ui-smoke has no Node/npm setup and gates screenshots.
        verify_frontend_match = re.search(
            r"^  verify-frontend:\n(.*?)(?=^  \S|\Z)",
            ci_text,
            flags=re.M | re.S,
        )
        self.assertIsNotNone(verify_frontend_match, "Could not locate verify-frontend job in ci.yml")
        assert verify_frontend_match is not None
        verify_frontend_block = verify_frontend_match.group(1)
        self.assertIn("python3 -X utf8 -m unittest -v tests.test_frontend_build_gate", verify_frontend_block)
        runner_text = (REPO_ROOT / "tests" / "helpers" / "frontend_gate_runner.py").read_text(encoding="utf-8")
        self.assertIn("scripts/check_picker_interactions.py", runner_text)
        has_direct_picker = "python3 -X utf8 scripts/check_picker_interactions.py" in verify_frontend_block
        has_concurrent_picker = 'RUN_PICKER_INTERACTIONS: "1"' in verify_frontend_block
        self.assertTrue(
            has_direct_picker or has_concurrent_picker,
            "verify-frontend must invoke scripts/check_picker_interactions.py directly or via RUN_PICKER_INTERACTIONS: \"1\"",
        )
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
        self.assertIn('-m unittest discover -s tests/pcbackup -p "test_companion_*.py" -v', win_wf)
        self.assertNotIn("test_backend_", win_wf)
        self.assertIn(
            "tests.test_release_command.ReleaseCommandTest.test_signing_openssl_discovery_parity_with_sdk_downloader",
            win_wf,
        )
        self.assertIn("scripts/build_pcbackup_companion.py", win_wf)
        self.assertIn("scripts/e2e_pcbackup_windows_exe.py", win_wf)


if __name__ == "__main__":
    unittest.main()

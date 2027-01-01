"""Unit tests for CodeQL pull request language gating classifier."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from scripts.ci_classify_codeql_scope import (
    ALL_CODEQL_LANGUAGES,
    DEFAULT_CODEQL_CONFIG_PATH,
    classify_codeql_languages,
    classify_path_languages,
    is_python_shebang_file,
    load_paths_ignore,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
ALL_LANGUAGES_LIST = [dict(entry) for entry in ALL_CODEQL_LANGUAGES]
PYTHON_ENTRY = {"language": "python", "queries": "security-extended"}
ACTIONS_ENTRY = {"language": "actions", "queries": "security-extended"}
JS_TS_ENTRY = {"language": "javascript-typescript", "queries": ""}


class CiClassifyCodeqlScopeTest(unittest.TestCase):
    def test_load_paths_ignore_reads_repo_codeql_config(self) -> None:
        patterns = load_paths_ignore(REPO_ROOT / DEFAULT_CODEQL_CONFIG_PATH)
        self.assertIn("tests/**", patterns)
        self.assertIn("demo/tests/**", patterns)
        self.assertIn("frontend/**/*.test.ts", patterns)
        self.assertIn("frontend/**/*.test.tsx", patterns)
        self.assertIn("scripts/nvr-motion-eval/**", patterns)
        self.assertIn("scripts/ui_smoke_walkthrough.py", patterns)
        self.assertIn("hub/web/assets/**", patterns)
        self.assertIn("adapters/*/ui/assets/**", patterns)

    def test_single_language_pull_requests(self) -> None:
        self.assertEqual(
            classify_codeql_languages(
                event_name="pull_request",
                paths=("hub/server.py", "hub/typing_stub.pyi"),
            ),
            [PYTHON_ENTRY],
        )

        js_ts_paths = (
            "frontend/src/App.tsx",
            "frontend/src/lib/formatBytes.ts",
            "vite.config.mts",
            "eslint.config.mjs",
            "scripts/helper.cjs",
            "scripts/helper.cts",
            "frontend/src/legacy.js",
            "frontend/src/legacy.jsx",
            "hub/web/index.html",
            "adapters/nvr/ui/index.html",
            "adapters/nvr/ui/fallback.htm",
        )
        for path in js_ts_paths:
            with self.subTest(js_ts_path=path):
                self.assertEqual(
                    classify_codeql_languages(
                        event_name="pull_request",
                        paths=(path,),
                    ),
                    [JS_TS_ENTRY],
                )

        for action_path in (
            ".github/workflows/ci.yml",
            ".github/workflows/windows-companion.yml",
            ".github/actions/custom-step/action.yml",
        ):
            with self.subTest(action_path=action_path):
                self.assertEqual(
                    classify_codeql_languages(
                        event_name="pull_request",
                        paths=(action_path,),
                    ),
                    [ACTIONS_ENTRY],
                )

    def test_multi_language_pull_requests(self) -> None:
        self.assertEqual(
            classify_codeql_languages(
                event_name="pull_request",
                paths=("hub/server.py", "frontend/src/App.tsx"),
            ),
            [PYTHON_ENTRY, JS_TS_ENTRY],
        )
        self.assertEqual(
            classify_codeql_languages(
                event_name="pull_request",
                paths=(".github/workflows/ci.yml", "scripts/build_catalog.py"),
            ),
            [PYTHON_ENTRY, ACTIONS_ENTRY],
        )
        self.assertEqual(
            classify_codeql_languages(
                event_name="pull_request",
                paths=(
                    "hub/server.py",
                    ".github/workflows/ci.yml",
                    "frontend/src/App.tsx",
                ),
            ),
            ALL_LANGUAGES_LIST,
        )

    def test_ignored_only_and_docs_only_pull_requests_return_empty_matrix(self) -> None:
        ignored_and_non_code_paths = (
            "tests/test_hub_server.py",
            "tests/nested/test_helper.py",
            "demo/tests/smoke.spec.ts",
            "frontend/top_level.test.ts",
            "frontend/src/lib/formatBytes.test.ts",
            "frontend/src/components/AdaptivePicker.test.tsx",
            "scripts/nvr-motion-eval/eval.py",
            "scripts/nvr-motion-eval/nested/run.py",
            "scripts/ui_smoke_walkthrough.py",
            "hub/web/assets/index-abc123.js",
            "adapters/nvr/ui/assets/chunk-xyz.js",
            "adapters/nvr/ui/styles.css",
            "README.md",
            "docs/VALIDATION.md",
            "adapters/pcbackup/spec.json",
            "hub/VERSION",
        )
        for path in ignored_and_non_code_paths:
            with self.subTest(path=path):
                self.assertEqual(
                    classify_codeql_languages(
                        event_name="pull_request",
                        paths=(path,),
                    ),
                    [],
                )

        self.assertEqual(
            classify_codeql_languages(
                event_name="pull_request",
                paths=ignored_and_non_code_paths,
            ),
            [],
        )

    def test_non_ignored_siblings_of_ignored_paths_still_trigger(self) -> None:
        self.assertEqual(
            classify_codeql_languages(
                event_name="pull_request",
                paths=("adapters/a/b/ui/assets/app.js",),
            ),
            [JS_TS_ENTRY],
        )
        self.assertEqual(
            classify_codeql_languages(
                event_name="pull_request",
                paths=("scripts/build_catalog.py",),
            ),
            [PYTHON_ENTRY],
        )

    def test_python_shebang_detection_real_and_synthetic(self) -> None:
        self.assertTrue(
            is_python_shebang_file("adapters/hub-store/native-page.cgi", repo_root=REPO_ROOT)
        )
        self.assertEqual(
            classify_codeql_languages(
                event_name="pull_request",
                paths=("adapters/hub-store/native-page.cgi",),
            ),
            [PYTHON_ENTRY],
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / ".github" / "codeql" / "codeql-config.yml"
            config.parent.mkdir(parents=True)
            config.write_text("paths-ignore:\n  - tests/**\n", encoding="utf-8")

            env_py = root / "bin" / "tool"
            env_py.parent.mkdir(parents=True)
            env_py.write_text("#!/usr/bin/env python3\nprint('hi')\n", encoding="utf-8")

            env_s_py = root / "bin" / "tool-s"
            env_s_py.write_text("#!/usr/bin/env -S python3 -u\nprint('hi')\n", encoding="utf-8")

            versioned_py = root / "bin" / "tool-ver"
            versioned_py.write_text("#! /usr/local/bin/Python3.12 -u\nprint('hi')\n", encoding="utf-8")

            not_py_config = root / "bin" / "python3-config"
            not_py_config.write_text("#!/usr/bin/env python3-config\necho hi\n", encoding="utf-8")

            env_only = root / "bin" / "env-only"
            env_only.write_text("#!/usr/bin/env -S\necho hi\n", encoding="utf-8")

            shell_script = root / "bin" / "helper.sh"
            shell_script.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")

            binary_file = root / "bin" / "blob.bin"
            binary_file.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00")

            self.assertEqual(
                classify_codeql_languages(
                    event_name="pull_request",
                    paths=("bin/tool",),
                    repo_root=root,
                ),
                [PYTHON_ENTRY],
            )
            self.assertEqual(
                classify_codeql_languages(
                    event_name="pull_request",
                    paths=("bin/tool-s",),
                    repo_root=root,
                ),
                [PYTHON_ENTRY],
            )
            self.assertEqual(
                classify_codeql_languages(
                    event_name="pull_request",
                    paths=("bin/tool-ver",),
                    repo_root=root,
                ),
                [PYTHON_ENTRY],
            )
            self.assertEqual(
                classify_codeql_languages(
                    event_name="pull_request",
                    paths=("bin/helper.sh", "bin/blob.bin", "bin/python3-config", "bin/env-only"),
                    repo_root=root,
                ),
                [],
            )
            self.assertEqual(classify_path_languages("bin/missing-file", repo_root=root), set())

    def test_config_and_classifier_changes_fail_open_to_all_languages(self) -> None:
        for trigger in (
            ".github/workflows/codeql.yml",
            ".github/codeql/codeql-config.yml",
            "scripts/ci_classify_codeql_scope.py",
        ):
            with self.subTest(trigger=trigger):
                self.assertEqual(
                    classify_codeql_languages(
                        event_name="pull_request",
                        paths=(trigger,),
                    ),
                    ALL_LANGUAGES_LIST,
                )

    def test_non_pr_events_and_git_errors_fail_open_to_all_languages(self) -> None:
        for event_name in ("push", "schedule", "workflow_dispatch"):
            with self.subTest(event_name=event_name):
                self.assertEqual(
                    classify_codeql_languages(event_name=event_name, paths=None),
                    ALL_LANGUAGES_LIST,
                )
                self.assertEqual(
                    classify_codeql_languages(event_name=event_name, paths=("README.md",)),
                    ALL_LANGUAGES_LIST,
                )

        for missing_paths in (None, ()):
            with self.subTest(missing_paths=missing_paths):
                self.assertEqual(
                    classify_codeql_languages(
                        event_name="pull_request",
                        paths=missing_paths,
                    ),
                    ALL_LANGUAGES_LIST,
                )

        # Missing CodeQL config file also fails open safely.
        self.assertEqual(
            classify_codeql_languages(
                event_name="pull_request",
                paths=("README.md",),
                config_path=REPO_ROOT / ".github" / "codeql" / "does-not-exist.yml",
            ),
            ALL_LANGUAGES_LIST,
        )

    def test_cli_writes_github_output_for_single_empty_fail_open_and_non_pr(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            changed_paths = tmp_dir / "codeql-changed-paths"
            github_output = tmp_dir / "github_output.txt"

            def run_cli(event_name: str, raw_paths: bytes | None) -> tuple[str, list[dict[str, str]]]:
                if raw_paths is None:
                    if changed_paths.exists():
                        changed_paths.unlink()
                else:
                    changed_paths.write_bytes(raw_paths)
                github_output.write_text("", encoding="utf-8")
                env = {
                    **os.environ,
                    "EVENT_NAME": event_name,
                    "RUNNER_TEMP": str(tmp_dir),
                    "GITHUB_OUTPUT": str(github_output),
                }
                proc = subprocess.run(
                    [sys.executable, str(REPO_ROOT / "scripts" / "ci_classify_codeql_scope.py")],
                    cwd=REPO_ROOT,
                    env=env,
                    check=True,
                    capture_output=True,
                    text=True,
                )
                outputs = dict(
                    line.split("=", 1)
                    for line in github_output.read_text(encoding="utf-8").splitlines()
                    if "=" in line
                )
                return proc.stdout, json.loads(outputs["languages"])

            stdout, langs = run_cli("pull_request", b"frontend/src/App.tsx\0README.md\0")
            self.assertIn("javascript-typescript", stdout)
            self.assertEqual(langs, [JS_TS_ENTRY])

            _, empty_langs = run_cli("pull_request", b"tests/test_hub_server.py\0README.md\0")
            self.assertEqual(empty_langs, [])

            _, fail_open_langs = run_cli("pull_request", None)
            self.assertEqual(fail_open_langs, ALL_LANGUAGES_LIST)

            _, push_langs = run_cli("push", None)
            self.assertEqual(push_langs, ALL_LANGUAGES_LIST)

    def test_codeql_workflow_preserves_security_and_sarif_contracts(self) -> None:
        wf = (REPO_ROOT / ".github" / "workflows" / "codeql.yml").read_text(encoding="utf-8")
        self.assertIn("\npermissions: {}\n", wf)
        self.assertIn("python3 scripts/ci_classify_codeql_scope.py", wf)
        self.assertIn("needs: changes", wf)
        self.assertIn("if: ${{ needs.changes.outputs.languages != '[]' }}", wf)
        self.assertIn("include: ${{ fromJSON(needs.changes.outputs.languages) }}", wf)
        self.assertIn('category: "/language:${{ matrix.language }}"', wf)
        self.assertIn("actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1", wf)
        self.assertIn("github/codeql-action/init@536ab0cf61cdc964bbc218ac93b5274e7c297b2c", wf)
        self.assertIn("github/codeql-action/analyze@536ab0cf61cdc964bbc218ac93b5274e7c297b2c", wf)

        changes_match = re.search(
            r"^  changes:\n(.*?)(?=^  \S|\Z)",
            wf,
            flags=re.M | re.S,
        )
        self.assertIsNotNone(changes_match, "Could not locate changes job in codeql.yml")
        assert changes_match is not None
        changes_block = changes_match.group(1)
        self.assertIn("contents: read", changes_block)
        self.assertNotIn("security-events: write", changes_block)


if __name__ == "__main__":
    unittest.main()

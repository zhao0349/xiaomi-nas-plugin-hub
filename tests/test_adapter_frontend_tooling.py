"""Contract tests verifying frontend tooling covers future adapters/*/frontend roots."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def _skip_frontend_build_gate() -> bool:
    return os.environ.get("SKIP_FRONTEND_BUILD_GATE", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }


def _build_node_env() -> dict[str, str]:
    env = dict(os.environ)
    nvmrc = (REPO_ROOT / ".nvmrc").read_text(encoding="utf-8").strip()
    toolcache = Path("/opt/hostedtoolcache/node")
    if toolcache.is_dir():
        candidates = sorted(toolcache.glob(f"{nvmrc}.*"), reverse=True)
        for cand in candidates:
            bin_dir = cand / "x64" / "bin"
            if (bin_dir / "node").is_file():
                env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
                break
    return env


def _require_node_and_modules(test_case: unittest.TestCase) -> tuple[str, dict[str, str]]:
    if _skip_frontend_build_gate():
        test_case.skipTest("SKIP_FRONTEND_BUILD_GATE is set; skipping Node frontend tooling tests")
    env = _build_node_env()
    node_bin = shutil.which("node", path=env.get("PATH"))
    test_case.assertIsNotNone(node_bin, "node must be available in CI/test environment")
    assert node_bin is not None
    if not (REPO_ROOT / "node_modules").is_dir():
        npm_bin = shutil.which("npm", path=env.get("PATH"))
        test_case.assertIsNotNone(npm_bin, "npm must be available to install node_modules")
        assert npm_bin is not None
        install_env = {k: v for k, v in env.items() if k != "NODE_ENV"}
        subprocess.run(
            [npm_bin, "ci", "--no-audit", "--no-fund"],
            cwd=REPO_ROOT,
            env=install_env,
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    return node_bin, env


def _link_node_modules(tmp_root: Path) -> None:
    target = REPO_ROOT / "node_modules"
    link = tmp_root / "node_modules"
    os.symlink(target, link, target_is_directory=True)


def _write_file(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


class AdapterFrontendToolingTest(unittest.TestCase):
    def test_tsconfig_typechecks_adapter_frontend_and_ignores_ui_output(self) -> None:
        node_bin, env = _require_node_and_modules(self)
        tsconfig_data = json.loads((REPO_ROOT / "tsconfig.json").read_text(encoding="utf-8"))
        self.assertIn("frontend/src", tsconfig_data.get("include", []))
        self.assertIn("adapters/*/frontend", tsconfig_data.get("include", []))

        tsc_js = REPO_ROOT / "node_modules" / "typescript" / "bin" / "tsc"
        with tempfile.TemporaryDirectory(prefix="adapter-tsconfig-") as tmp:
            tmp_root = Path(tmp)
            _link_node_modules(tmp_root)
            shutil.copy2(REPO_ROOT / "tsconfig.json", tmp_root / "tsconfig.json")
            _write_file(tmp_root / "frontend" / "src" / "ok.ts", "export const baseVal: number = 1;\n")
            _write_file(
                tmp_root / "adapters" / "sample" / "frontend" / "bad.ts",
                'export const broken: number = "not-a-number";\n',
            )
            _write_file(
                tmp_root / "adapters" / "sample" / "ui" / "ignored.ts",
                'export const ignored: number = "not-checked";\n',
            )

            proc = subprocess.run(
                [node_bin, str(tsc_js), "-p", str(tmp_root / "tsconfig.json"), "--noEmit"],
                cwd=tmp_root,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            output = proc.stdout + proc.stderr
            self.assertNotEqual(proc.returncode, 0, "Expected tsc to fail on adapters/sample/frontend/bad.ts")
            self.assertIn("adapters/sample/frontend/bad.ts", output)
            self.assertIn("TS2322", output)
            self.assertNotIn("adapters/sample/ui/ignored.ts", output)

            _write_file(
                tmp_root / "adapters" / "sample" / "frontend" / "bad.ts",
                "export const fixed: number = 42;\n",
            )
            proc_ok = subprocess.run(
                [node_bin, str(tsc_js), "-p", str(tmp_root / "tsconfig.json"), "--noEmit"],
                cwd=tmp_root,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            self.assertEqual(proc_ok.returncode, 0, proc_ok.stdout + proc_ok.stderr)

    def test_eslint_lints_adapter_frontend_hooks_and_test_globals_while_ignoring_ui(self) -> None:
        node_bin, env = _require_node_and_modules(self)
        eslint_js = REPO_ROOT / "node_modules" / "eslint" / "bin" / "eslint.js"

        with tempfile.TemporaryDirectory(prefix="adapter-eslint-") as tmp:
            tmp_root = Path(tmp)
            _link_node_modules(tmp_root)
            shutil.copy2(REPO_ROOT / "eslint.config.mjs", tmp_root / "eslint.config.mjs")
            _write_file(
                tmp_root / "adapters" / "sample" / "frontend" / "BadHook.tsx",
                "\n".join(
                    [
                        "import { useEffect } from 'react';",
                        "export function BadHook({ enabled }: { enabled: boolean }) {",
                        "  const unusedLocal = 1;",
                        "  if (enabled) {",
                        "    useEffect(() => {}, []);",
                        "  }",
                        "  return null;",
                        "}",
                        "",
                    ]
                ),
            )
            _write_file(
                tmp_root / "adapters" / "sample" / "frontend" / "sample.test.ts",
                "\n".join(
                    [
                        "export function checkGlobals(): string {",
                        "  return `${typeof window}:${typeof process}`;",
                        "}",
                        "",
                    ]
                ),
            )
            _write_file(
                tmp_root / "adapters" / "sample" / "ui" / "ignored.tsx",
                "export function Ignored() { const unusedInUi = 1; return null; }\n",
            )

            proc = subprocess.run(
                [node_bin, str(eslint_js), ".", "--max-warnings=0", "--format", "json"],
                cwd=tmp_root,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            self.assertNotEqual(proc.returncode, 0, "Expected ESLint to flag adapters/sample/frontend/BadHook.tsx")
            results = json.loads(proc.stdout)
            by_rel = {
                Path(entry["filePath"]).resolve().relative_to(tmp_root.resolve()).as_posix(): entry
                for entry in results
            }
            self.assertIn("adapters/sample/frontend/BadHook.tsx", by_rel)
            bad_rules = {msg["ruleId"] for msg in by_rel["adapters/sample/frontend/BadHook.tsx"]["messages"]}
            self.assertIn("react-hooks/rules-of-hooks", bad_rules)
            self.assertIn("@typescript-eslint/no-unused-vars", bad_rules)

            self.assertIn("adapters/sample/frontend/sample.test.ts", by_rel)
            self.assertEqual(by_rel["adapters/sample/frontend/sample.test.ts"]["messages"], [])
            self.assertNotIn("adapters/sample/ui/ignored.tsx", by_rel)

    def test_unit_test_runner_discovers_and_executes_adapter_frontend_tests(self) -> None:
        node_bin, env = _require_node_and_modules(self)
        runner_url = (REPO_ROOT / "frontend" / "scripts" / "run-unit-tests.mjs").as_uri()

        with tempfile.TemporaryDirectory(prefix="adapter-unit-tests-") as tmp:
            tmp_root = Path(tmp)
            _write_file(
                tmp_root / "frontend" / "src" / "base.test.ts",
                "\n".join(
                    [
                        "import assert from 'node:assert/strict';",
                        "import test from 'node:test';",
                        "test('base', () => { assert.equal(1 + 1, 2); });",
                        "",
                    ]
                ),
            )
            _write_file(
                tmp_root / "adapters" / "sample" / "frontend" / "widget.test.ts",
                "\n".join(
                    [
                        "import assert from 'node:assert/strict';",
                        "import test from 'node:test';",
                        "test('adapter widget', () => { assert.equal('ok'.toUpperCase(), 'OK'); });",
                        "",
                    ]
                ),
            )
            _write_file(
                tmp_root / "adapters" / "sample" / "ui" / "ignored.test.ts",
                "throw new Error('ui bundle test should not be discovered');\n",
            )
            _write_file(
                tmp_root / "adapters" / "sample" / "runtime" / "ignored.test.ts",
                "throw new Error('runtime test should not be discovered');\n",
            )
            _write_file(
                tmp_root / "demo" / "tests" / "demo.test.ts",
                "throw new Error('demo test must stay isolated in test:demo');\n",
            )

            discover_script = (
                f"import path from 'node:path';"
                f"import {{ discoverFrontendUnitTestRoots, discoverTestFiles }} from {json.dumps(runner_url)};"
                f"const baseDir = {json.dumps(str(tmp_root))};"
                "const frontendTests = discoverTestFiles(discoverFrontendUnitTestRoots(baseDir), baseDir);"
                "const demoTests = discoverTestFiles(path.join(baseDir, 'demo', 'tests'), baseDir);"
                "console.log(JSON.stringify({ frontendTests, demoTests }));"
            )
            proc = subprocess.run(
                [node_bin, "--input-type=module", "-e", discover_script],
                cwd=REPO_ROOT,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=True,
            )
            payload = json.loads(proc.stdout)
            self.assertEqual(
                payload["frontendTests"],
                [
                    "adapters/sample/frontend/widget.test.ts",
                    "frontend/src/base.test.ts",
                ],
            )
            self.assertEqual(payload["demoTests"], ["demo/tests/demo.test.ts"])

            exec_script = (
                f"import {{ discoverFrontendUnitTestRoots, runDiscoveredTsxTests }} from {json.dumps(runner_url)};"
                f"const baseDir = {json.dumps(str(tmp_root))};"
                "runDiscoveredTsxTests({"
                "  rootDirs: discoverFrontendUnitTestRoots(baseDir),"
                "  baseDir,"
                "  emptyMessage: 'empty',"
                "  signalLabel: 'test',"
                "  rawArgs: [],"
                "});"
            )
            run_ok = subprocess.run(
                [node_bin, "--input-type=module", "-e", exec_script],
                cwd=REPO_ROOT,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            self.assertEqual(run_ok.returncode, 0, run_ok.stdout + run_ok.stderr)

            _write_file(
                tmp_root / "adapters" / "sample" / "frontend" / "widget.test.ts",
                "\n".join(
                    [
                        "import assert from 'node:assert/strict';",
                        "import test from 'node:test';",
                        "test('adapter widget fails', () => { assert.equal(1, 2); });",
                        "",
                    ]
                ),
            )
            run_fail = subprocess.run(
                [node_bin, "--input-type=module", "-e", exec_script],
                cwd=REPO_ROOT,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            self.assertNotEqual(run_fail.returncode, 0, "Expected failing adapter frontend test to fail runner")

    def test_prohibited_aria_label_scanner_covers_adapter_frontend_and_ignores_ui(self) -> None:
        node_bin, env = _require_node_and_modules(self)
        scanner_url = (REPO_ROOT / "frontend" / "scripts" / "check-prohibited-aria-labels.mjs").as_uri()

        with tempfile.TemporaryDirectory(prefix="adapter-aria-") as tmp:
            tmp_root = Path(tmp)
            _write_file(
                tmp_root / "frontend" / "src" / "Clean.tsx",
                'export function Clean() { return <section aria-label="主区域" />; }\n',
            )
            _write_file(
                tmp_root / "adapters" / "sample" / "frontend" / "Bad.tsx",
                'export function Bad() { return <div aria-label="禁止标签" />; }\n',
            )
            _write_file(
                tmp_root / "adapters" / "sample" / "frontend" / "Good.tsx",
                'export function Good() { return <div role="group" aria-label="允许分组" />; }\n',
            )
            _write_file(
                tmp_root / "adapters" / "sample" / "ui" / "Ignored.tsx",
                'export function Ignored() { return <span aria-label="构建产物忽略" />; }\n',
            )

            scan_script = (
                f"import {{ scanProhibitedAriaLabels }} from {json.dumps(scanner_url)};"
                f"console.log(JSON.stringify(scanProhibitedAriaLabels({json.dumps(str(tmp_root))})));"
            )
            proc = subprocess.run(
                [node_bin, "--input-type=module", "-e", scan_script],
                cwd=REPO_ROOT,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=True,
            )
            violations = json.loads(proc.stdout)
            self.assertEqual(
                violations,
                [
                    {
                        "file": "adapters/sample/frontend/Bad.tsx",
                        "line": 1,
                        "tag": "div",
                        "snippet": '<div aria-label="禁止标签" />',
                    }
                ],
            )


if __name__ == "__main__":
    unittest.main()

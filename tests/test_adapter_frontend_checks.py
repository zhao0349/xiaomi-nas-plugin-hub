"""Regression tests proving pure-Python frontend static gates cover adapters/*/frontend/."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tests.test_frontend_build_gate import (
    _find_comma_pseudo_violations,
    _find_native_form_control_violations,
    _iter_frontend_source_files,
)


class AdapterFrontendChecksTest(unittest.TestCase):
    def test_iter_frontend_source_files_covers_frontend_src_and_adapter_frontends(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            expected_files = (
                "frontend/src/App.tsx",
                "adapters/dockerctl/frontend/DockerWorkbench.tsx",
                "adapters/115sync/frontend/sub/Panel.tsx",
            )
            ignored_files = (
                "adapters/dockerctl/ui/index.tsx",
                "adapters/dockerctl/runtime/frontend/helper.tsx",
                "adapters/frontend/Loose.tsx",
            )
            for rel in (*expected_files, *ignored_files):
                target = root / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("export {};\n", encoding="utf-8")

            discovered = [
                path.relative_to(root).as_posix()
                for path in _iter_frontend_source_files("*.tsx", root)
            ]
            self.assertEqual(discovered, sorted(expected_files))

    def test_native_form_control_gate_catches_adapter_frontend_violations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Shared primitives under frontend/src/components/ remain exempted.
            for rel, snippet in (
                ("frontend/src/components/HyperGlassTextarea.tsx", "export const T = () => <textarea />;\n"),
                ("frontend/src/components/HyperGlassNumberInput.tsx", 'export const N = () => <input type="number" />;\n'),
                ("frontend/src/components/HyperGlassRadio.tsx", 'export const R = () => <input type="radio" />;\n'),
                ("frontend/src/components/HyperGlassCheckbox.tsx", 'export const C = () => <input type="checkbox" />;\n'),
                (
                    "adapters/dockerctl/frontend/AllowedSwitch.tsx",
                    'export const S = () => <input type="checkbox" role="switch" />;\n',
                ),
            ):
                target = root / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(snippet, encoding="utf-8")

            self.assertEqual(_find_native_form_control_violations(root), [])

            # Identically named files under adapters/*/frontend/ are NOT exempted.
            for rel, snippet in (
                ("adapters/dockerctl/frontend/components/HyperGlassTextarea.tsx", "export const A = () => <textarea />;\n"),
                (
                    "adapters/dockerctl/frontend/BadForm.tsx",
                    "\n".join(
                        [
                            "export function BadForm() {",
                            "  return (",
                            "    <div>",
                            "      <select />",
                            '      <input type="number" />',
                            '      <input type="radio" />',
                            '      <input type="checkbox" />',
                            "    </div>",
                            "  );",
                            "}",
                            "",
                        ]
                    ),
                ),
            ):
                target = root / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(snippet, encoding="utf-8")

            violations = _find_native_form_control_violations(root)
            self.assertEqual(len(violations), 5, violations)
            self.assertTrue(
                any("adapters/dockerctl/frontend/components/HyperGlassTextarea.tsx:1 use HyperGlassTextarea:" in v for v in violations),
                violations,
            )
            self.assertTrue(
                any("adapters/dockerctl/frontend/BadForm.tsx:4 use AdaptivePicker:" in v for v in violations),
                violations,
            )
            self.assertTrue(
                any("adapters/dockerctl/frontend/BadForm.tsx:5 use HyperGlassNumberInput:" in v for v in violations),
                violations,
            )
            self.assertTrue(
                any("adapters/dockerctl/frontend/BadForm.tsx:6 use HyperGlassRadio:" in v for v in violations),
                violations,
            )
            self.assertTrue(
                any("adapters/dockerctl/frontend/BadForm.tsx:7 use HyperGlassCheckbox:" in v for v in violations),
                violations,
            )

    def test_comma_pseudo_css_gate_catches_adapter_frontend_violations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for rel, css in (
                ("frontend/src/styles/ok.css", "/* :not(a, b) */\n.a:not(.x):not(:disabled) { color: red; }\n"),
                ("adapters/dockerctl/frontend/ok.css", ".card:not(.hidden) { display: block; }\n"),
                ("adapters/dockerctl/ui/styles.css", ".generated:not(.a, .b) { display: none; }\n"),
                ("adapters/dockerctl/frontend/bad.css", ".row:has(:not(:disabled), .active) {\n  opacity: 1;\n}\n"),
            ):
                target = root / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(css, encoding="utf-8")

            violations = _find_comma_pseudo_violations(root)
            self.assertEqual(
                violations,
                ["adapters/dockerctl/frontend/bad.css:1: .row:has(:not(:disabled), .active) {"],
            )


if __name__ == "__main__":
    unittest.main()

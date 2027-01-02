"""Regression tests for concurrent frontend gate runner failure diagnostics."""

from __future__ import annotations

from contextlib import redirect_stdout
import hashlib
import io
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from tests.helpers import frontend_gate_runner as runner


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class FrontendGateRunnerDiagnosticsTest(unittest.TestCase):
    def test_missing_artifact_and_concurrent_check_failure_both_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_root = Path(tmp)
            chunk = repo_root / "adapters" / "nvr" / "ui" / "assets" / "chunks" / "a.js"
            chunk.parent.mkdir(parents=True, exist_ok=True)
            chunk.write_text("console.log('ok');\n", encoding="utf-8")

            missing_bundle = repo_root / "hub" / "web" / "styles.css"
            missing_bundle.parent.mkdir(parents=True, exist_ok=True)
            missing_bundle.write_text("body{}\n", encoding="utf-8")

            stale_bundle = repo_root / "hub" / "web" / "index.html"
            stale_bundle.write_text("<html>before</html>\n", encoding="utf-8")

            hashes_before = {
                missing_bundle: _sha256(missing_bundle),
                stale_bundle: _sha256(stale_bundle),
                chunk: _sha256(chunk),
            }

            def fake_subprocess_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
                script = cmd[-1]
                if script == "lint":
                    return subprocess.CompletedProcess(cmd, 1, stdout="eslint error: no-unused-vars\n")
                if script == "build:bundle":
                    # Simulate a build exiting 0 while deleting one expected artifact and mutating another.
                    missing_bundle.unlink()
                    stale_bundle.write_text("<html>after</html>\n", encoding="utf-8")
                    return subprocess.CompletedProcess(cmd, 0, stdout="vite build complete\n")
                return subprocess.CompletedProcess(cmd, 0, stdout=f"{script} passed\n")

            buf = io.StringIO()
            with (
                mock.patch.object(runner.subprocess, "run", side_effect=fake_subprocess_run),
                redirect_stdout(buf),
            ):
                results, failure_message = runner.run_concurrent_frontend_checks(
                    repo_root=repo_root,
                    npm_bin="npm",
                    build_env={"NODE_ENV": "production"},
                    collect_nvr_chunks=lambda: [chunk],
                    nvr_chunks_before=[chunk],
                    hashes_before=hashes_before,
                    sha256_fn=_sha256,
                    include_picker=False,
                )

            printed = buf.getvalue()
            self.assertIsNotNone(failure_message)
            assert failure_message is not None

            # Both failures (lint + missing/stale bundle freshness) are visible and fail the gate.
            self.assertIn("npm run lint", failure_message)
            self.assertIn("eslint error: no-unused-vars", failure_message)
            self.assertIn("bundle freshness", failure_message)
            self.assertIn("hub/web/styles.css is missing after build", failure_message)
            self.assertIn("FileNotFoundError", failure_message)
            self.assertIn("hub/web/index.html is out of sync with frontend/src", failure_message)

            # Completed passing checks are still printed in the buffered summary report.
            self.assertIn("=== [FAIL] npm run lint", printed)
            self.assertIn("=== [PASS] npm run typecheck", printed)
            self.assertIn("=== [PASS] npm run test:unit", printed)
            self.assertIn("=== [PASS] npm run build:bundle", printed)
            self.assertIn("=== [FAIL] bundle freshness", printed)
            self.assertEqual(len(results), 5)

    def test_missing_artifact_alone_still_fails_with_all_check_reports(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_root = Path(tmp)
            bundle = repo_root / "hub" / "web" / "styles.css"
            bundle.parent.mkdir(parents=True, exist_ok=True)
            bundle.write_text("body{}\n", encoding="utf-8")
            hashes_before = {bundle: _sha256(bundle)}

            def fake_subprocess_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
                if cmd[-1] == "build:bundle":
                    bundle.unlink()
                return subprocess.CompletedProcess(cmd, 0, stdout=f"{cmd[-1]} ok\n")

            buf = io.StringIO()
            with (
                mock.patch.object(runner.subprocess, "run", side_effect=fake_subprocess_run),
                redirect_stdout(buf),
            ):
                results, failure_message = runner.run_concurrent_frontend_checks(
                    repo_root=repo_root,
                    npm_bin="npm",
                    build_env={"NODE_ENV": "production"},
                    collect_nvr_chunks=lambda: [],
                    nvr_chunks_before=[],
                    hashes_before=hashes_before,
                    sha256_fn=_sha256,
                    include_picker=False,
                )

            printed = buf.getvalue()
            self.assertIsNotNone(failure_message)
            assert failure_message is not None
            self.assertIn("bundle freshness", failure_message)
            self.assertIn("hub/web/styles.css is missing after build", failure_message)
            self.assertIn("=== [PASS] npm run lint", printed)
            self.assertIn("=== [PASS] npm run typecheck", printed)
            self.assertIn("=== [PASS] npm run test:unit", printed)
            self.assertIn("=== [PASS] npm run build:bundle", printed)
            self.assertIn("=== [FAIL] bundle freshness", printed)
            self.assertEqual([r.returncode for r in results], [0, 0, 0, 0, 1])

    def test_command_execution_oserror_aggregates_with_other_completed_checks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_root = Path(tmp)
            bundle = repo_root / "hub" / "web" / "styles.css"
            bundle.parent.mkdir(parents=True, exist_ok=True)
            bundle.write_text("body{}\n", encoding="utf-8")
            hashes_before = {bundle: _sha256(bundle)}

            def fake_subprocess_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
                script = cmd[-1]
                if script == "typecheck":
                    raise FileNotFoundError("npm executable missing")
                if script == "lint":
                    return subprocess.CompletedProcess(cmd, 1, stdout="lint failure detail\n")
                return subprocess.CompletedProcess(cmd, 0, stdout=f"{script} ok\n")

            buf = io.StringIO()
            with (
                mock.patch.object(runner.subprocess, "run", side_effect=fake_subprocess_run),
                redirect_stdout(buf),
            ):
                results, failure_message = runner.run_concurrent_frontend_checks(
                    repo_root=repo_root,
                    npm_bin="npm",
                    build_env={"NODE_ENV": "production"},
                    collect_nvr_chunks=lambda: [],
                    nvr_chunks_before=[],
                    hashes_before=hashes_before,
                    sha256_fn=_sha256,
                    include_picker=False,
                )

            printed = buf.getvalue()
            self.assertIsNotNone(failure_message)
            assert failure_message is not None
            self.assertIn("npm run lint", failure_message)
            self.assertIn("lint failure detail", failure_message)
            self.assertIn("npm run typecheck", failure_message)
            self.assertIn("FileNotFoundError: npm executable missing", failure_message)
            self.assertIn("=== [PASS] npm run test:unit", printed)
            self.assertIn("=== [PASS] npm run build:bundle", printed)
            self.assertIn("=== [PASS] bundle freshness", printed)
            self.assertEqual([r.returncode for r in results], [1, 1, 0, 0, 0])

    def test_nvr_chunk_read_error_aggregates_with_other_failures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_root = Path(tmp)
            bundle = repo_root / "hub" / "web" / "styles.css"
            bundle.parent.mkdir(parents=True, exist_ok=True)
            bundle.write_text("body{}\n", encoding="utf-8")
            hashes_before = {bundle: _sha256(bundle)}

            def fake_subprocess_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
                if cmd[-1] == "test:unit":
                    return subprocess.CompletedProcess(cmd, 1, stdout="unit test boom\n")
                return subprocess.CompletedProcess(cmd, 0, stdout=f"{cmd[-1]} ok\n")

            def broken_collect() -> list[Path]:
                raise PermissionError("chunks directory unreadable")

            buf = io.StringIO()
            with (
                mock.patch.object(runner.subprocess, "run", side_effect=fake_subprocess_run),
                redirect_stdout(buf),
            ):
                results, failure_message = runner.run_concurrent_frontend_checks(
                    repo_root=repo_root,
                    npm_bin="npm",
                    build_env={"NODE_ENV": "production"},
                    collect_nvr_chunks=broken_collect,
                    nvr_chunks_before=[],
                    hashes_before=hashes_before,
                    sha256_fn=_sha256,
                    include_picker=False,
                )

            printed = buf.getvalue()
            self.assertIsNotNone(failure_message)
            assert failure_message is not None
            self.assertIn("npm run test:unit", failure_message)
            self.assertIn("unit test boom", failure_message)
            self.assertIn("bundle freshness", failure_message)
            self.assertIn("PermissionError: chunks directory unreadable", failure_message)
            self.assertIn("=== [PASS] npm run lint", printed)
            self.assertIn("=== [PASS] npm run typecheck", printed)
            self.assertIn("=== [PASS] npm run build:bundle", printed)
            self.assertEqual([r.returncode for r in results], [0, 0, 1, 0, 1])


if __name__ == "__main__":
    unittest.main()

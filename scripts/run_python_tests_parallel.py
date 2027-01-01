#!/usr/bin/env python3
"""Run stdlib unittest modules in parallel across isolated subprocesses.

Discovers test modules with ``unittest.TestLoader().discover()``, fails
immediately on import/load errors, schedules modules in longest-processing-time
first (LPT) order across worker subprocesses, and verifies that the sum of
executed tests matches the exact discovered test count.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import dataclasses
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Iterable

REPO_ROOT = Path(__file__).resolve().parents[1]

# Measured relative duration weights (seconds) for the top 12 slowest modules.
# Unlisted or newly added modules automatically fall back to their discovered
# test-case count.
SLOW_MODULE_WEIGHTS: dict[str, float] = {
    "test_micloudbackup_backend": 90.0,
    "test_micloudbackup_rebuild_structured": 67.0,
    "test_hub_installer": 51.0,
    "test_declarative_manifest_contract": 40.0,
    "test_pcbackup_backend": 40.0,
    "test_hub_server": 38.0,
    "test_micloudbackup_rebuild_media": 37.0,
    "test_plugin_distribution": 27.0,
    "test_update_catalog_mirrors": 24.0,
    "test_release_command": 22.0,
    "test_micloudbackup_structured": 20.0,
    "test_hub_deploy": 18.0,
}

# Modules that rewrite shared tracked files in place (e.g. `npm run build`
# regenerating hub/web and adapters/*/ui) and therefore must not overlap with
# tests that read or package those directories.
SERIAL_MODULES: frozenset[str] = frozenset({"test_frontend_build_gate"})


@dataclasses.dataclass(frozen=True)
class ModuleResult:
    module: str
    expected_tests: int
    tests_run: int
    failures: int
    errors: int
    skipped: int
    expected_failures: int
    unexpected_successes: int
    returncode: int
    duration_s: float
    output: str
    report_error: str | None = None

    @property
    def ok(self) -> bool:
        return (
            self.returncode == 0
            and self.report_error is None
            and self.failures == 0
            and self.errors == 0
            and self.unexpected_successes == 0
            and self.tests_run == self.expected_tests
        )


def _iter_tests(suite: unittest.TestSuite) -> Iterable[unittest.TestCase]:
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from _iter_tests(item)
        else:
            yield item


def _normalize_module_name(name: str, start_dir_name: str) -> str:
    prefix = f"{start_dir_name}."
    if name.startswith(prefix):
        return name[len(prefix) :]
    return name


def _module_weight(module_name: str, test_count: int, start_dir_name: str) -> float:
    short_name = _normalize_module_name(module_name, start_dir_name)
    if short_name in SLOW_MODULE_WEIGHTS:
        return SLOW_MODULE_WEIGHTS[short_name]
    if module_name in SLOW_MODULE_WEIGHTS:
        return SLOW_MODULE_WEIGHTS[module_name]
    return float(max(test_count, 1))


def discover_modules(
    start_dir: str,
    pattern: str,
) -> tuple[dict[str, int], list[unittest.TestCase]]:
    """Discover all test modules and separate out any loader/import failures."""
    for entry in (str(REPO_ROOT), str(Path.cwd().resolve())):
        if entry not in sys.path:
            sys.path.insert(0, entry)
    loader = unittest.TestLoader()
    suite = loader.discover(start_dir, pattern=pattern)
    module_counts: dict[str, int] = {}
    failed_loads: list[unittest.TestCase] = []
    for test in _iter_tests(suite):
        mod = test.__class__.__module__
        if mod == "unittest.loader":
            failed_loads.append(test)
            continue
        module_counts[mod] = module_counts.get(mod, 0) + 1
    return module_counts, failed_loads


def _run_worker(module_name: str, report_path: Path, verbosity: int) -> int:
    loader = unittest.TestLoader()
    suite = loader.loadTestsFromName(module_name)
    runner = unittest.TextTestRunner(stream=sys.stderr, verbosity=verbosity)
    result = runner.run(suite)
    payload = {
        "module": module_name,
        "tests_run": result.testsRun,
        "failures": len(result.failures),
        "errors": len(result.errors),
        "skipped": len(result.skipped),
        "expected_failures": len(result.expectedFailures),
        "unexpected_successes": len(result.unexpectedSuccesses),
        "was_successful": result.wasSuccessful(),
    }
    report_path.write_text(json.dumps(payload), encoding="utf-8")
    return 0 if result.wasSuccessful() else 1


def _execute_module_subprocess(
    module_name: str,
    expected_tests: int,
    start_dir: Path,
    report_dir: Path,
    verbosity: int,
) -> ModuleResult:
    safe_name = module_name.replace(".", "_")
    report_path = report_dir / f"{safe_name}.json"

    env = dict(os.environ)
    search_paths = [str(Path.cwd().resolve()), str(start_dir.resolve())]
    if env.get("PYTHONPATH"):
        search_paths.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(search_paths)

    cmd = [
        sys.executable,
        "-X",
        "utf8",
        str(Path(__file__).resolve()),
        "--_worker-module",
        module_name,
        "--_worker-report",
        str(report_path),
        "--verbosity",
        str(verbosity),
    ]

    started = time.monotonic()
    proc = subprocess.run(
        cmd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    duration_s = time.monotonic() - started

    combined_parts = []
    if proc.stdout:
        combined_parts.append(proc.stdout)
    if proc.stderr:
        combined_parts.append(proc.stderr)
    combined_output = "\n".join(part.rstrip("\n") for part in combined_parts if part)

    if not report_path.is_file():
        return ModuleResult(
            module=module_name,
            expected_tests=expected_tests,
            tests_run=0,
            failures=0,
            errors=1,
            skipped=0,
            expected_failures=0,
            unexpected_successes=0,
            returncode=proc.returncode or 1,
            duration_s=duration_s,
            output=combined_output,
            report_error="worker exited without writing test result report",
        )

    try:
        data = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return ModuleResult(
            module=module_name,
            expected_tests=expected_tests,
            tests_run=0,
            failures=0,
            errors=1,
            skipped=0,
            expected_failures=0,
            unexpected_successes=0,
            returncode=proc.returncode or 1,
            duration_s=duration_s,
            output=combined_output,
            report_error=f"invalid worker report JSON: {exc}",
        )

    tests_run = int(data.get("tests_run", 0))
    report_error = None
    if tests_run != expected_tests:
        report_error = (
            f"executed test count mismatch for {module_name}: "
            f"ran {tests_run}, discovered {expected_tests}"
        )

    return ModuleResult(
        module=module_name,
        expected_tests=expected_tests,
        tests_run=tests_run,
        failures=int(data.get("failures", 0)),
        errors=int(data.get("errors", 0)),
        skipped=int(data.get("skipped", 0)),
        expected_failures=int(data.get("expected_failures", 0)),
        unexpected_successes=int(data.get("unexpected_successes", 0)),
        returncode=proc.returncode,
        duration_s=duration_s,
        output=combined_output,
        report_error=report_error,
    )


def _format_summary_line(index: int, total: int, result: ModuleResult) -> str:
    width = len(str(total))
    status = "PASS" if result.ok else "FAIL"
    details = [f"{result.tests_run} tests"]
    if result.skipped:
        details.append(f"{result.skipped} skipped")
    if result.failures:
        details.append(f"{result.failures} failed")
    if result.errors:
        details.append(f"{result.errors} errors")
    if result.unexpected_successes:
        details.append(f"{result.unexpected_successes} unexpected successes")
    if result.report_error:
        details.append(result.report_error)
    details.append(f"{result.duration_s:.2f}s")
    return f"[{index:>{width}}/{total}] {status} {result.module} ({', '.join(details)})"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Run Python unittest modules across isolated worker subprocesses "
            "in longest-processing-time-first (LPT) order."
        ),
    )
    parser.add_argument(
        "--start-dir",
        default="tests",
        help="Directory to discover test modules from (default: tests).",
    )
    parser.add_argument(
        "--pattern",
        default="test*.py",
        help="File pattern for unittest discovery (default: test*.py).",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=max(1, os.cpu_count() or 4),
        help="Number of concurrent worker subprocesses (default: local CPU count).",
    )
    parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        metavar="MODULE",
        help=(
            "Exclude a discovered test module (may be repeated; accepts both "
            "'test_foo' and 'tests.test_foo')."
        ),
    )
    parser.add_argument(
        "--verbosity",
        type=int,
        default=1,
        choices=(0, 1, 2),
        help="Unittest verbosity inside each worker subprocess (default: 1).",
    )
    parser.add_argument("--_worker-module", help=argparse.SUPPRESS)
    parser.add_argument("--_worker-report", type=Path, help=argparse.SUPPRESS)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args._worker_module is not None:
        if args._worker_report is None:
            parser.error("--_worker-report is required with --_worker-module")
        return _run_worker(args._worker_module, args._worker_report, args.verbosity)

    if args.workers < 1:
        parser.error("--workers must be >= 1")

    start_dir = Path(args.start_dir)
    start_dir_name = start_dir.name

    wall_start = time.monotonic()
    discovered_counts, failed_loads = discover_modules(args.start_dir, args.pattern)

    if failed_loads:
        print(
            f"Test discovery failed with {len(failed_loads)} load error(s):",
            file=sys.stderr,
            flush=True,
        )
        unittest.TextTestRunner(stream=sys.stderr, verbosity=2).run(
            unittest.TestSuite(failed_loads)
        )
        return 1

    if not discovered_counts:
        print(
            f"No test modules discovered under {args.start_dir!r} matching {args.pattern!r}.",
            file=sys.stderr,
            flush=True,
        )
        return 1

    excluded_keys = {
        _normalize_module_name(item.strip(), start_dir_name)
        for item in args.exclude
        if item.strip()
    }
    excluded_raw = {item.strip() for item in args.exclude if item.strip()}

    selected_counts: dict[str, int] = {}
    excluded_counts: dict[str, int] = {}
    for mod, count in discovered_counts.items():
        short = _normalize_module_name(mod, start_dir_name)
        if mod in excluded_raw or short in excluded_keys:
            excluded_counts[mod] = count
        else:
            selected_counts[mod] = count

    discovered_total = sum(discovered_counts.values())
    excluded_total = sum(excluded_counts.values())
    expected_total = sum(selected_counts.values())

    if not selected_counts:
        print(
            f"All {len(discovered_counts)} discovered module(s) were excluded; nothing to run.",
            file=sys.stderr,
            flush=True,
        )
        return 1

    parallel_modules = [
        mod
        for mod in selected_counts
        if _normalize_module_name(mod, start_dir_name) not in SERIAL_MODULES
        and mod not in SERIAL_MODULES
    ]
    serial_modules = [
        mod
        for mod in selected_counts
        if _normalize_module_name(mod, start_dir_name) in SERIAL_MODULES
        or mod in SERIAL_MODULES
    ]

    # Longest-processing-time-first (LPT) ordering with alphabetical tie-break.
    parallel_modules.sort(
        key=lambda m: (-_module_weight(m, selected_counts[m], start_dir_name), m)
    )
    serial_modules.sort()

    exclude_note = (
        f", excluded {len(excluded_counts)} module(s) / {excluded_total} test(s)"
        if excluded_counts
        else ""
    )
    print(
        f"Running {len(selected_counts)}/{len(discovered_counts)} test modules "
        f"({expected_total}/{discovered_total} tests{exclude_note}) "
        f"across {args.workers} worker(s)...",
        flush=True,
    )

    results: list[ModuleResult] = []
    total_modules = len(selected_counts)
    completed = 0

    with tempfile.TemporaryDirectory(prefix="pytests-parallel-") as tmp_dir:
        report_dir = Path(tmp_dir)

        if parallel_modules:
            with concurrent.futures.ThreadPoolExecutor(
                max_workers=args.workers
            ) as executor:
                future_to_mod = {
                    executor.submit(
                        _execute_module_subprocess,
                        mod,
                        selected_counts[mod],
                        start_dir,
                        report_dir,
                        args.verbosity,
                    ): mod
                    for mod in parallel_modules
                }
                for future in concurrent.futures.as_completed(future_to_mod):
                    result = future.result()
                    completed += 1
                    results.append(result)
                    print(
                        _format_summary_line(completed, total_modules, result),
                        flush=True,
                    )

        for mod in serial_modules:
            result = _execute_module_subprocess(
                mod,
                selected_counts[mod],
                start_dir,
                report_dir,
                args.verbosity,
            )
            completed += 1
            results.append(result)
            print(
                _format_summary_line(completed, total_modules, result),
                flush=True,
            )

    wall_elapsed = time.monotonic() - wall_start
    total_executed = sum(r.tests_run for r in results)
    total_skipped = sum(r.skipped for r in results)
    total_failures = sum(r.failures for r in results)
    total_errors = sum(r.errors for r in results)
    total_unexpected = sum(r.unexpected_successes for r in results)
    failed_results = [r for r in results if not r.ok]

    completed_modules = {r.module for r in results}
    missing_modules = sorted(set(selected_counts) - completed_modules)

    if failed_results:
        print("\n" + "=" * 72, file=sys.stderr)
        print(
            f"FAILING MODULES ({len(failed_results)}/{total_modules}):",
            file=sys.stderr,
        )
        print("=" * 72, file=sys.stderr)
        for res in sorted(failed_results, key=lambda r: r.module):
            print(f"\n--- {res.module} (exit={res.returncode}) ---", file=sys.stderr)
            if res.report_error:
                print(f"ERROR: {res.report_error}", file=sys.stderr)
            if res.output:
                print(res.output, file=sys.stderr)
            else:
                print("(no output captured)", file=sys.stderr)

    count_mismatch = (
        total_executed != expected_total
        or total_executed + excluded_total != discovered_total
        or bool(missing_modules)
    )
    if count_mismatch:
        print(
            f"\nERROR: Test execution count verification failed: "
            f"executed={total_executed}, expected={expected_total}, "
            f"excluded={excluded_total}, discovered={discovered_total}, "
            f"missing_modules={missing_modules}",
            file=sys.stderr,
            flush=True,
        )

    status_label = "OK" if (not failed_results and not count_mismatch) else "FAILED"
    print(
        f"\n{status_label}: ran {total_executed}/{expected_total} tests across "
        f"{len(results)}/{total_modules} modules in {wall_elapsed:.2f}s "
        f"(workers={args.workers}, skipped={total_skipped}, "
        f"failures={total_failures}, errors={total_errors}, "
        f"unexpected_successes={total_unexpected}).",
        flush=True,
    )

    return 0 if (not failed_results and not count_mismatch) else 1


if __name__ == "__main__":
    raise SystemExit(main())

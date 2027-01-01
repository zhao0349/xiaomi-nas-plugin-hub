#!/usr/bin/env python3
"""Run stdlib unittest suites in parallel across isolated worker subprocesses.

Discovers tests with ``unittest.TestLoader().discover()``, fails immediately on
import/load errors, partitions discovered groups across LPT-balanced worker
subprocesses (with file-mutating suites like ``test_frontend_build_gate`` kept
strictly serial), executes the actual discovered ``TestCase`` instances without
reloading via ``loadTestsFromName``, and verifies exact test-ID multiset parity.
"""

from __future__ import annotations

import argparse
import collections
import concurrent.futures
import dataclasses
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.loader
import unittest.suite
from pathlib import Path
from typing import Iterable

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_TESTS_DIR = (REPO_ROOT / "tests").resolve()

# Measured relative duration weights (seconds) for the top 12 slowest modules.
# Unlisted or newly added groups automatically fall back to their discovered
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
# regenerating hub/web and adapters/*/ui) and therefore must run strictly
# serially after all parallel workers finish.
SERIAL_MODULES: frozenset[str] = frozenset({"test_frontend_build_gate"})

# Gate modules that must be present and executed when running the repository's
# default `tests/` suite unless explicitly excluded by `--exclude`.
DEFAULT_REQUIRED_MODULES: tuple[str, ...] = ("test_frontend_build_gate",)


@dataclasses.dataclass(frozen=True)
class GroupResult:
    group: str
    expected_ids: tuple[str, ...]
    selected_ids: tuple[str, ...]
    started_ids: tuple[str, ...]
    tests_run: int
    failures: int
    errors: int
    skipped: int
    expected_failures: int
    unexpected_successes: int
    fixture_skips: tuple[str, ...]
    duration_s: float
    output: str
    was_successful: bool
    report_error: str | None = None

    @property
    def expected_tests(self) -> int:
        return len(self.expected_ids)

    @property
    def ok(self) -> bool:
        return (
            self.was_successful
            and self.report_error is None
            and self.failures == 0
            and self.errors == 0
            and self.unexpected_successes == 0
            and sorted(self.selected_ids) == sorted(self.expected_ids)
        )


@dataclasses.dataclass(frozen=True)
class WorkerRunResult:
    label: str
    groups: tuple[GroupResult, ...]
    returncode: int
    duration_s: float
    output: str
    report_error: str | None = None

    @property
    def ok(self) -> bool:
        return (
            self.returncode == 0
            and self.report_error is None
            and all(group.ok for group in self.groups)
        )


class _TrackingTextTestResult(unittest.TextTestResult):
    """TextTestResult that records every started test ID and fixture-level skip."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)
        self.started_ids: list[str] = []
        self.fixture_skips: list[str] = []

    def startTest(self, test: unittest.TestCase) -> None:
        super().startTest(test)
        self.started_ids.append(test.id())

    def addSkip(self, test: unittest.TestCase, reason: str) -> None:
        super().addSkip(test, reason)
        if isinstance(test, unittest.suite._ErrorHolder):
            self.fixture_skips.append(test.id())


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


def _group_key(test: unittest.TestCase) -> str:
    mod = test.__class__.__module__
    if mod == "unittest.loader":
        return f"__loader__:{test.id()}"
    if mod == "unittest.case":
        return f"__case__:{test.id()}"
    return mod


def _matches_module_selector(
    group_key: str,
    selectors_raw: set[str],
    selectors_short: set[str],
    start_dir_name: str,
) -> bool:
    if group_key in selectors_raw:
        return True
    short = _normalize_module_name(group_key, start_dir_name)
    return short in selectors_short


def _group_weight(group_key: str, test_count: int, start_dir_name: str) -> float:
    short_name = _normalize_module_name(group_key, start_dir_name)
    if short_name in SLOW_MODULE_WEIGHTS:
        return SLOW_MODULE_WEIGHTS[short_name]
    if group_key in SLOW_MODULE_WEIGHTS:
        return SLOW_MODULE_WEIGHTS[group_key]
    return float(max(test_count, 1))


def _ensure_import_paths() -> None:
    for entry in (str(REPO_ROOT), str(Path.cwd().resolve())):
        if entry not in sys.path:
            sys.path.insert(0, entry)


def discover_groups(
    start_dir: str,
    pattern: str,
) -> tuple[dict[str, list[unittest.TestCase]], list[unittest.TestCase]]:
    """Discover all tests via unittest.TestLoader.discover() and group them.

    Genuine ``unittest.loader._FailedTest`` load/import failures are separated so
    the runner can fail fast with full tracebacks, while ``ModuleSkipped`` and
    ``FunctionTestCase`` instances are preserved in their own exact groups.
    """
    _ensure_import_paths()
    loader = unittest.TestLoader()
    suite = loader.discover(start_dir, pattern=pattern)
    groups: dict[str, list[unittest.TestCase]] = {}
    failed_loads: list[unittest.TestCase] = []
    for test in _iter_tests(suite):
        if isinstance(test, unittest.loader._FailedTest):
            failed_loads.append(test)
            continue
        key = _group_key(test)
        groups.setdefault(key, []).append(test)
    return groups, failed_loads


def _verify_started_multiset(
    group_key: str,
    expected_ids: list[str],
    started_ids: list[str],
    fixture_skips: list[str],
    was_successful: bool,
) -> str | None:
    if not was_successful:
        return None
    expected_counter = collections.Counter(expected_ids)
    started_counter = collections.Counter(started_ids)
    if not fixture_skips:
        if started_counter != expected_counter:
            missing = sorted((expected_counter - started_counter).elements())
            extra = sorted((started_counter - expected_counter).elements())
            return (
                f"executed test ID multiset mismatch for {group_key}: "
                f"missing={missing[:5]} (total {len(missing)}), "
                f"extra={extra[:5]} (total {len(extra)})"
            )
        return None
    extra = sorted((started_counter - expected_counter).elements())
    if extra:
        return (
            f"unexpected test IDs executed for {group_key}: "
            f"extra={extra[:5]} (total {len(extra)})"
        )
    return None


def _run_worker(
    spec_path: Path,
    report_path: Path,
    start_dir: str,
    pattern: str,
    verbosity: int,
) -> int:
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    label = str(spec["label"])
    assigned_groups: list[dict[str, object]] = list(spec["groups"])

    discovered_groups, failed_loads = discover_groups(start_dir, pattern)
    if failed_loads:
        buf = io.StringIO()
        unittest.TextTestRunner(stream=buf, verbosity=2).run(
            unittest.TestSuite(failed_loads)
        )
        payload = {
            "label": label,
            "groups": [],
            "report_error": f"worker discovery encountered {len(failed_loads)} load error(s)",
            "output": buf.getvalue(),
        }
        report_path.write_text(json.dumps(payload), encoding="utf-8")
        return 1

    group_reports: list[dict[str, object]] = []
    all_ok = True

    for entry in assigned_groups:
        key = str(entry["key"])
        expected_ids = [str(item) for item in entry["expected_ids"]]  # type: ignore[union-attr]
        selected_tests = discovered_groups.get(key, [])
        selected_ids = [test.id() for test in selected_tests]

        if sorted(selected_ids) != sorted(expected_ids):
            expected_counter = collections.Counter(expected_ids)
            selected_counter = collections.Counter(selected_ids)
            missing = sorted((expected_counter - selected_counter).elements())
            extra = sorted((selected_counter - expected_counter).elements())
            all_ok = False
            group_reports.append(
                {
                    "group": key,
                    "expected_ids": expected_ids,
                    "selected_ids": selected_ids,
                    "started_ids": [],
                    "tests_run": 0,
                    "failures": 0,
                    "errors": 1,
                    "skipped": 0,
                    "expected_failures": 0,
                    "unexpected_successes": 0,
                    "fixture_skips": [],
                    "duration_s": 0.0,
                    "output": "",
                    "was_successful": False,
                    "report_error": (
                        f"worker discovered test ID multiset mismatch for {key}: "
                        f"missing={missing[:5]} (total {len(missing)}), "
                        f"extra={extra[:5]} (total {len(extra)})"
                    ),
                }
            )
            continue

        stream = io.StringIO()
        runner = unittest.TextTestRunner(
            stream=stream,
            verbosity=verbosity,
            resultclass=_TrackingTextTestResult,
        )
        started = time.monotonic()
        result = runner.run(unittest.TestSuite(selected_tests))
        duration_s = time.monotonic() - started
        assert isinstance(result, _TrackingTextTestResult)

        was_successful = result.wasSuccessful()
        report_error = _verify_started_multiset(
            key,
            expected_ids,
            result.started_ids,
            result.fixture_skips,
            was_successful,
        )
        group_ok = was_successful and report_error is None
        if not group_ok:
            all_ok = False

        group_reports.append(
            {
                "group": key,
                "expected_ids": expected_ids,
                "selected_ids": selected_ids,
                "started_ids": result.started_ids,
                "tests_run": result.testsRun,
                "failures": len(result.failures),
                "errors": len(result.errors),
                "skipped": len(result.skipped),
                "expected_failures": len(result.expectedFailures),
                "unexpected_successes": len(result.unexpectedSuccesses),
                "fixture_skips": result.fixture_skips,
                "duration_s": duration_s,
                "output": stream.getvalue().rstrip("\n"),
                "was_successful": was_successful,
                "report_error": report_error,
            }
        )

    payload = {
        "label": label,
        "groups": group_reports,
        "report_error": None,
        "output": "",
    }
    report_path.write_text(json.dumps(payload), encoding="utf-8")
    return 0 if all_ok else 1


def _execute_worker_subprocess(
    label: str,
    assigned_groups: list[tuple[str, list[str]]],
    start_dir: str,
    pattern: str,
    work_dir: Path,
    verbosity: int,
) -> WorkerRunResult:
    safe_label = "".join(ch if ch.isalnum() else "_" for ch in label)
    spec_path = work_dir / f"{safe_label}_spec.json"
    report_path = work_dir / f"{safe_label}_report.json"

    spec_payload = {
        "label": label,
        "groups": [
            {"key": key, "expected_ids": expected_ids}
            for key, expected_ids in assigned_groups
        ],
    }
    spec_path.write_text(json.dumps(spec_payload), encoding="utf-8")

    env = dict(os.environ)
    search_paths = [str(REPO_ROOT), str(Path.cwd().resolve())]
    if env.get("PYTHONPATH"):
        search_paths.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(search_paths)

    cmd = [
        sys.executable,
        "-X",
        "utf8",
        str(Path(__file__).resolve()),
        "--start-dir",
        start_dir,
        "--pattern",
        pattern,
        "--verbosity",
        str(verbosity),
        "--_worker-spec",
        str(spec_path),
        "--_worker-report",
        str(report_path),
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
        return WorkerRunResult(
            label=label,
            groups=(),
            returncode=proc.returncode or 1,
            duration_s=duration_s,
            output=combined_output,
            report_error="worker exited without writing test result report",
        )

    try:
        data = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return WorkerRunResult(
            label=label,
            groups=(),
            returncode=proc.returncode or 1,
            duration_s=duration_s,
            output=combined_output,
            report_error=f"invalid worker report JSON: {exc}",
        )

    raw_groups = data.get("groups", [])
    parsed_groups = tuple(
        GroupResult(
            group=str(item["group"]),
            expected_ids=tuple(str(x) for x in item.get("expected_ids", ())),
            selected_ids=tuple(str(x) for x in item.get("selected_ids", ())),
            started_ids=tuple(str(x) for x in item.get("started_ids", ())),
            tests_run=int(item.get("tests_run", 0)),
            failures=int(item.get("failures", 0)),
            errors=int(item.get("errors", 0)),
            skipped=int(item.get("skipped", 0)),
            expected_failures=int(item.get("expected_failures", 0)),
            unexpected_successes=int(item.get("unexpected_successes", 0)),
            fixture_skips=tuple(str(x) for x in item.get("fixture_skips", ())),
            duration_s=float(item.get("duration_s", 0.0)),
            output=str(item.get("output", "")),
            was_successful=bool(item.get("was_successful", False)),
            report_error=(
                str(item["report_error"])
                if item.get("report_error") is not None
                else None
            ),
        )
        for item in raw_groups
    )

    worker_output = combined_output
    if data.get("output"):
        extra = str(data["output"]).rstrip("\n")
        worker_output = f"{worker_output}\n{extra}".strip() if worker_output else extra

    return WorkerRunResult(
        label=label,
        groups=parsed_groups,
        returncode=proc.returncode,
        duration_s=duration_s,
        output=worker_output,
        report_error=(
            str(data["report_error"]) if data.get("report_error") is not None else None
        ),
    )


def _format_group_line(index: int, total: int, result: GroupResult) -> str:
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
    return f"[{index:>{width}}/{total}] {status} {result.group} ({', '.join(details)})"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Run Python unittest suites across LPT-balanced worker subprocesses "
            "while preserving exact unittest.TestLoader.discover() semantics."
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
            "Exclude a discovered test group (may be repeated; accepts both "
            "'test_foo' and 'tests.test_foo')."
        ),
    )
    parser.add_argument(
        "--require-module",
        action="append",
        default=[],
        metavar="MODULE",
        help=(
            "Require a discovered test module to be present and executed "
            "(may be repeated; accepts both 'test_foo' and 'tests.test_foo')."
        ),
    )
    parser.add_argument(
        "--verbosity",
        type=int,
        default=1,
        choices=(0, 1, 2),
        help="Unittest verbosity inside each worker subprocess (default: 1).",
    )
    parser.add_argument("--_worker-spec", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--_worker-report", type=Path, help=argparse.SUPPRESS)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args._worker_spec is not None:
        if args._worker_report is None:
            parser.error("--_worker-report is required with --_worker-spec")
        return _run_worker(
            args._worker_spec,
            args._worker_report,
            args.start_dir,
            args.pattern,
            args.verbosity,
        )

    if args.workers < 1:
        parser.error("--workers must be >= 1")

    start_dir_path = Path(args.start_dir)
    start_dir_name = start_dir_path.name

    wall_start = time.monotonic()
    discovered_groups, failed_loads = discover_groups(args.start_dir, args.pattern)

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

    if not discovered_groups:
        print(
            f"No test groups discovered under {args.start_dir!r} matching {args.pattern!r}.",
            file=sys.stderr,
            flush=True,
        )
        return 1

    excluded_raw = {item.strip() for item in args.exclude if item.strip()}
    excluded_short = {
        _normalize_module_name(item, start_dir_name) for item in excluded_raw
    }

    selected_groups: dict[str, list[str]] = {}
    excluded_groups: dict[str, list[str]] = {}
    for key, tests in discovered_groups.items():
        ids = [test.id() for test in tests]
        if _matches_module_selector(key, excluded_raw, excluded_short, start_dir_name):
            excluded_groups[key] = ids
        else:
            selected_groups[key] = ids

    required_modules: list[str] = [
        item.strip() for item in args.require_module if item.strip()
    ]
    if (
        start_dir_path.resolve() == DEFAULT_TESTS_DIR
        and args.pattern == "test*.py"
    ):
        for default_req in DEFAULT_REQUIRED_MODULES:
            if not _matches_module_selector(
                default_req, excluded_raw, excluded_short, start_dir_name
            ):
                if default_req not in required_modules:
                    required_modules.append(default_req)

    missing_required: list[str] = []
    required_group_keys: dict[str, list[str]] = {}
    for req in required_modules:
        req_raw = {req}
        req_short = {_normalize_module_name(req, start_dir_name)}
        matched = [
            key
            for key, ids in selected_groups.items()
            if ids and _matches_module_selector(key, req_raw, req_short, start_dir_name)
        ]
        if not matched:
            missing_required.append(req)
        else:
            required_group_keys[req] = matched

    if missing_required:
        print(
            "ERROR: Required test module(s) missing, excluded, or discovered with 0 tests: "
            + ", ".join(sorted(missing_required)),
            file=sys.stderr,
            flush=True,
        )
        return 1

    all_discovered_ids = [
        test.id() for tests in discovered_groups.values() for test in tests
    ]
    excluded_ids = [item for ids in excluded_groups.values() for item in ids]
    expected_selected_ids = [item for ids in selected_groups.values() for item in ids]

    if not selected_groups:
        print(
            f"All {len(discovered_groups)} discovered group(s) were excluded; nothing to run.",
            file=sys.stderr,
            flush=True,
        )
        return 1

    serial_raw = set(SERIAL_MODULES)
    serial_short = {
        _normalize_module_name(item, start_dir_name) for item in SERIAL_MODULES
    }

    parallel_keys = [
        key
        for key in selected_groups
        if not _matches_module_selector(key, serial_raw, serial_short, start_dir_name)
    ]
    serial_keys = sorted(
        key
        for key in selected_groups
        if _matches_module_selector(key, serial_raw, serial_short, start_dir_name)
    )

    num_shards = min(args.workers, len(parallel_keys)) if parallel_keys else 0
    buckets: list[list[str]] = [[] for _ in range(num_shards)]
    loads: list[float] = [0.0] * num_shards
    for key in sorted(
        parallel_keys,
        key=lambda k: (-_group_weight(k, len(selected_groups[k]), start_dir_name), k),
    ):
        target = min(range(num_shards), key=lambda idx: (loads[idx], idx))
        buckets[target].append(key)
        loads[target] += _group_weight(key, len(selected_groups[key]), start_dir_name)

    partitioned_ids = [
        test_id
        for bucket in buckets
        for key in bucket
        for test_id in selected_groups[key]
    ] + [test_id for key in serial_keys for test_id in selected_groups[key]]
    if sorted(partitioned_ids) != sorted(expected_selected_ids):
        print(
            f"ERROR: Internal partition ID mismatch: "
            f"partitioned={len(partitioned_ids)}, expected={len(expected_selected_ids)}",
            file=sys.stderr,
            flush=True,
        )
        return 1

    exclude_note = (
        f", excluded {len(excluded_groups)} group(s) / {len(excluded_ids)} test(s)"
        if excluded_groups
        else ""
    )
    serial_note = f", {len(serial_keys)} serial gate group(s)" if serial_keys else ""
    print(
        f"Running {len(selected_groups)}/{len(discovered_groups)} test groups "
        f"({len(expected_selected_ids)}/{len(all_discovered_ids)} tests"
        f"{exclude_note}{serial_note}) across {num_shards} parallel shard(s)...",
        flush=True,
    )

    worker_results: list[WorkerRunResult] = []
    group_results: list[GroupResult] = []
    total_groups = len(selected_groups)
    completed_groups = 0

    with tempfile.TemporaryDirectory(prefix="pytests-parallel-") as tmp_dir:
        work_dir = Path(tmp_dir)

        if buckets:
            with concurrent.futures.ThreadPoolExecutor(
                max_workers=num_shards
            ) as executor:
                futures = [
                    executor.submit(
                        _execute_worker_subprocess,
                        f"shard {idx + 1}/{num_shards}",
                        [(key, selected_groups[key]) for key in bucket],
                        args.start_dir,
                        args.pattern,
                        work_dir,
                        args.verbosity,
                    )
                    for idx, bucket in enumerate(buckets)
                ]
                for future in concurrent.futures.as_completed(futures):
                    worker_res = future.result()
                    worker_results.append(worker_res)
                    for gres in worker_res.groups:
                        completed_groups += 1
                        group_results.append(gres)
                        print(
                            _format_group_line(completed_groups, total_groups, gres),
                            flush=True,
                        )
                    if worker_res.report_error:
                        print(
                            f"FAIL {worker_res.label}: {worker_res.report_error}",
                            file=sys.stderr,
                            flush=True,
                        )

        for key in serial_keys:
            worker_res = _execute_worker_subprocess(
                f"serial:{key}",
                [(key, selected_groups[key])],
                args.start_dir,
                args.pattern,
                work_dir,
                args.verbosity,
            )
            worker_results.append(worker_res)
            for gres in worker_res.groups:
                completed_groups += 1
                group_results.append(gres)
                print(
                    _format_group_line(completed_groups, total_groups, gres),
                    flush=True,
                )
            if worker_res.report_error:
                print(
                    f"FAIL {worker_res.label}: {worker_res.report_error}",
                    file=sys.stderr,
                    flush=True,
                )

    wall_elapsed = time.monotonic() - wall_start
    total_tests_run = sum(r.tests_run for r in group_results)
    total_skipped = sum(r.skipped for r in group_results)
    total_failures = sum(r.failures for r in group_results)
    total_errors = sum(r.errors for r in group_results)
    total_unexpected = sum(r.unexpected_successes for r in group_results)
    any_fixture_skips = any(r.fixture_skips for r in group_results)

    failed_workers = [w for w in worker_results if not w.ok]
    failed_groups = [g for g in group_results if not g.ok]

    if failed_workers or failed_groups:
        print("\n" + "=" * 72, file=sys.stderr)
        print(
            f"FAILING GROUPS ({len(failed_groups)}/{total_groups}) / "
            f"WORKERS ({len(failed_workers)}/{len(worker_results)}):",
            file=sys.stderr,
        )
        print("=" * 72, file=sys.stderr)
        for wres in sorted(failed_workers, key=lambda w: w.label):
            if wres.report_error or not wres.groups:
                print(
                    f"\n--- {wres.label} (exit={wres.returncode}) ---",
                    file=sys.stderr,
                )
                if wres.report_error:
                    print(f"ERROR: {wres.report_error}", file=sys.stderr)
                if wres.output:
                    print(wres.output, file=sys.stderr)
        for gres in sorted(failed_groups, key=lambda g: g.group):
            print(f"\n--- {gres.group} ---", file=sys.stderr)
            if gres.report_error:
                print(f"ERROR: {gres.report_error}", file=sys.stderr)
            if gres.output:
                print(gres.output, file=sys.stderr)
            else:
                print("(no output captured)", file=sys.stderr)

    completed_group_map = {g.group: g for g in group_results}
    missing_groups = sorted(set(selected_groups) - set(completed_group_map))
    all_selected_reported = [
        item for g in group_results for item in g.selected_ids
    ]
    all_started_reported = [
        item for g in group_results for item in g.started_ids
    ]

    verification_errors: list[str] = []
    if missing_groups:
        verification_errors.append(f"missing_groups={missing_groups}")
    if sorted(all_selected_reported) != sorted(expected_selected_ids):
        verification_errors.append(
            f"selected ID multiset mismatch (reported={len(all_selected_reported)}, "
            f"expected={len(expected_selected_ids)})"
        )
    if (
        not failed_groups
        and not failed_workers
        and not any_fixture_skips
        and sorted(all_started_reported) != sorted(expected_selected_ids)
    ):
        verification_errors.append(
            f"executed ID multiset mismatch (started={len(all_started_reported)}, "
            f"expected={len(expected_selected_ids)})"
        )
    if len(all_selected_reported) + len(excluded_ids) != len(all_discovered_ids):
        verification_errors.append(
            f"total coverage mismatch (selected={len(all_selected_reported)}, "
            f"excluded={len(excluded_ids)}, discovered={len(all_discovered_ids)})"
        )
    for req, matched_keys in required_group_keys.items():
        if not any(
            key in completed_group_map and completed_group_map[key].ok
            for key in matched_keys
        ):
            verification_errors.append(
                f"required module {req!r} did not complete successfully"
            )

    if verification_errors:
        print(
            "\nERROR: Test execution verification failed: "
            + "; ".join(verification_errors),
            file=sys.stderr,
            flush=True,
        )

    ok = not failed_workers and not failed_groups and not verification_errors
    status_label = "OK" if ok else "FAILED"
    print(
        f"\n{status_label}: ran {total_tests_run}/{len(expected_selected_ids)} tests across "
        f"{len(group_results)}/{total_groups} groups in {wall_elapsed:.2f}s "
        f"(workers={args.workers}, skipped={total_skipped}, "
        f"failures={total_failures}, errors={total_errors}, "
        f"unexpected_successes={total_unexpected}).",
        flush=True,
    )

    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

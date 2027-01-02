#!/usr/bin/env python3
"""Run a balanced unittest shard using measured per-module timing weights.

Note: ``--record-timings`` performs a read-modify-write on the weights JSON
manifest and is intended for serial, single-writer maintenance only (do not
invoke ``--record-timings`` concurrently against the same weights file).
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
import unittest
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path

EXCLUDED_MODULES = frozenset({"test_frontend_build_gate", "tests.test_frontend_build_gate"})
DEFAULT_WEIGHTS_PATH = Path("tests/shard_weights.json")
DEFAULT_SHARD1_OFFSET = 2.0
DEFAULT_FALLBACK_WEIGHT = 2.0


def iter_tests(suite: unittest.TestSuite) -> Iterable[unittest.TestCase]:
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from iter_tests(item)
        else:
            yield item


def group_key(test: unittest.TestCase) -> str:
    mod = test.__class__.__module__
    if mod == "unittest.loader":
        return f"__loader__:{test.id()}"
    if mod == "unittest.case":
        return f"__case__:{test.id()}"
    return mod


def load_weights(weights_path: Path) -> dict[str, float]:
    """Load per-module duration weights, tolerating missing or malformed manifests."""
    if not weights_path.is_file():
        return {}
    try:
        raw = json.loads(weights_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(
            f"Warning: could not read shard weights from {weights_path}: {exc}; using fallback weights.",
            file=sys.stderr,
            flush=True,
        )
        return {}
    if not isinstance(raw, dict):
        print(
            f"Warning: shard weights manifest {weights_path} is not a JSON object; using fallback weights.",
            file=sys.stderr,
            flush=True,
        )
        return {}

    weights: dict[str, float] = {}
    for key, value in raw.items():
        if (
            isinstance(key, str)
            and isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value)
            and value > 0
        ):
            weights[key] = float(value)
    return weights


def save_weights(weights_path: Path, weights: Mapping[str, float]) -> None:
    """Write normalized module duration weights as sorted JSON with a trailing newline."""
    normalized = {
        key: max(round(float(value), 2), 0.01)
        for key, value in sorted(weights.items())
        if isinstance(key, str)
        and isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value >= 0
    }
    weights_path.parent.mkdir(parents=True, exist_ok=True)
    weights_path.write_text(
        json.dumps(normalized, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def discover_groups(
    start_dir: str,
    *,
    excluded_modules: frozenset[str] = EXCLUDED_MODULES,
) -> tuple[dict[str, list[unittest.TestCase]], list[str], int]:
    discovered = unittest.TestLoader().discover(start_dir)
    groups: dict[str, list[unittest.TestCase]] = {}
    discovered_ids: list[str] = []
    excluded_count = 0

    for test in iter_tests(discovered):
        mod = test.__class__.__module__
        if mod in excluded_modules:
            excluded_count += 1
            continue
        key = group_key(test)
        groups.setdefault(key, []).append(test)
        discovered_ids.append(test.id())

    if excluded_count == 0 and start_dir == "tests":
        raise SystemExit(
            "Expected test_frontend_build_gate to be discovered under tests/ "
            "(it runs separately in verify-frontend)."
        )

    if not groups:
        raise SystemExit(f"Discovered 0 test groups under {start_dir!r}.")

    return groups, discovered_ids, excluded_count


def lookup_weight(
    name: str,
    weights: Mapping[str, float],
    fallback_weight: float = DEFAULT_FALLBACK_WEIGHT,
) -> float:
    if name in weights:
        return weights[name]
    if name.startswith("tests."):
        short_name = name.removeprefix("tests.")
        if short_name in weights:
            return weights[short_name]
    return fallback_weight


def partition_groups(
    groups: Mapping[str, Sequence[unittest.TestCase]],
    discovered_ids: Sequence[str],
    shard_total: int,
    *,
    weights: Mapping[str, float] | None = None,
    shard1_offset: float = DEFAULT_SHARD1_OFFSET,
    fallback_weight: float = DEFAULT_FALLBACK_WEIGHT,
) -> tuple[list[list[str]], list[float]]:
    if shard_total < 1:
        raise SystemExit(f"Invalid shard_total={shard_total}; expected >= 1.")

    weight_map = weights or {}
    buckets: list[list[str]] = [[] for _ in range(shard_total)]
    loads: list[float] = [0.0] * shard_total
    loads[0] = float(shard1_offset)

    ordered_names = sorted(
        groups,
        key=lambda name: (-lookup_weight(name, weight_map, fallback_weight), name),
    )
    for name in ordered_names:
        target = min(range(shard_total), key=lambda idx: (loads[idx], idx))
        buckets[target].append(name)
        loads[target] += lookup_weight(name, weight_map, fallback_weight)

    partitioned_ids = [
        test.id()
        for bucket in buckets
        for name in bucket
        for test in groups[name]
    ]
    if sorted(partitioned_ids) != sorted(discovered_ids):
        raise SystemExit(
            "Shard partition ID mismatch: "
            f"partitioned {len(partitioned_ids)} vs discovered {len(discovered_ids)}"
        )

    return buckets, loads


class _TimedModuleSuite(unittest.TestSuite):
    """Thin TestSuite wrapper that records wall-clock elapsed time per module.

    Flushes the module's own class/module fixtures before stopping the timer
    when nested inside an outer TestSuite so teardown durations are attributed
    to the owning module (including the final module in a shard) while
    preserving standard unittest execution and lifecycle semantics.
    """

    def __init__(
        self,
        module_name: str,
        tests: Iterable[unittest.TestCase],
        timings: dict[str, float],
    ) -> None:
        super().__init__(tests)
        self._module_name = module_name
        self._timings = timings

    def run(self, result: unittest.TestResult, debug: bool = False) -> unittest.TestResult:
        entered_outer = getattr(result, "_testRunEntered", False)
        started = time.monotonic()
        try:
            res = super().run(result, debug=debug)
            if entered_outer and not debug:
                self._tearDownPreviousClass(None, result)
                self._handleModuleTearDown(result)
                result._previousTestClass = None
            return res
        finally:
            self._timings[self._module_name] = time.monotonic() - started


def format_timing_summary(timings: Mapping[str, float]) -> str:
    entries = sorted(timings.items(), key=lambda item: (-item[1], item[0]))
    parts = [f"{name}={elapsed:.2f}s" for name, elapsed in entries]
    total = sum(timings.values())
    return f"Module timings ({len(entries)} groups, {total:.2f}s total): " + ", ".join(parts)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Discover and run a balanced unittest shard using JSON duration weights."
    )
    parser.add_argument(
        "--shard-index",
        type=int,
        default=None,
        help="1-based shard index (defaults to SHARD_INDEX env var, or 1).",
    )
    parser.add_argument(
        "--shard-total",
        type=int,
        default=None,
        help="Total number of shards (defaults to SHARD_TOTAL env var, or 1).",
    )
    parser.add_argument(
        "--start-dir",
        default=None,
        help="Unittest discovery directory (defaults to UNITTEST_START_DIR env var, or 'tests').",
    )
    parser.add_argument(
        "--weights-file",
        type=Path,
        default=None,
        help=f"Path to JSON timing manifest (defaults to SHARD_WEIGHTS_FILE or {DEFAULT_WEIGHTS_PATH}).",
    )
    parser.add_argument(
        "--shard1-offset",
        type=float,
        default=DEFAULT_SHARD1_OFFSET,
        help=f"Initial load offset in seconds for shard 1 (default: {DEFAULT_SHARD1_OFFSET}).",
    )
    parser.add_argument(
        "--fallback-weight",
        type=float,
        default=DEFAULT_FALLBACK_WEIGHT,
        help=f"Default weight in seconds for unlisted modules (default: {DEFAULT_FALLBACK_WEIGHT}).",
    )
    parser.add_argument(
        "--record-timings",
        action="store_true",
        help=(
            "Record measured per-module durations into the weights JSON file after a passing run "
            "(serial single-writer only; do not run concurrently against the same weights file)."
        ),
    )
    return parser.parse_args(argv)


def _resolve_shard_bounds(args: argparse.Namespace) -> tuple[int, int]:
    env_index = os.environ.get("SHARD_INDEX")
    env_total = os.environ.get("SHARD_TOTAL")

    shard_index = args.shard_index if args.shard_index is not None else (
        int(env_index) if env_index is not None else 1
    )
    shard_total = args.shard_total if args.shard_total is not None else (
        int(env_total) if env_total is not None else 1
    )

    if shard_total < 1 or not (1 <= shard_index <= shard_total):
        raise SystemExit(
            f"Invalid shard configuration: shard_index={shard_index}, shard_total={shard_total}."
        )
    return shard_index, shard_total


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    shard_index, shard_total = _resolve_shard_bounds(args)
    start_dir = args.start_dir or os.environ.get("UNITTEST_START_DIR", "tests")
    weights_path = args.weights_file or Path(
        os.environ.get("SHARD_WEIGHTS_FILE", str(DEFAULT_WEIGHTS_PATH))
    )

    cwd = str(Path.cwd().resolve())
    if cwd not in sys.path:
        sys.path.insert(0, cwd)

    groups, discovered_ids, excluded_count = discover_groups(start_dir)
    weights = load_weights(weights_path)
    buckets, loads = partition_groups(
        groups,
        discovered_ids,
        shard_total,
        weights=weights,
        shard1_offset=args.shard1_offset,
        fallback_weight=args.fallback_weight,
    )

    selected_groups = buckets[shard_index - 1]
    if not selected_groups:
        if start_dir == "tests":
            raise SystemExit(
                f"Shard {shard_index}/{shard_total} selected 0 test groups from {len(groups)} discovered groups."
            )
        print(
            f"Shard {shard_index}/{shard_total} has 0 assigned groups "
            f"({len(groups)} total discovered groups).",
            flush=True,
        )
        return 0

    selected_test_count = sum(len(groups[name]) for name in selected_groups)
    print(
        f"Running shard {shard_index}/{shard_total} "
        f"({len(selected_groups)}/{len(groups)} groups, {selected_test_count}/{len(discovered_ids)} tests, "
        f"est_load={loads[shard_index - 1]:.2f}s, excluded {excluded_count} frontend gate tests): "
        f"{', '.join(selected_groups)}",
        flush=True,
    )

    timings: dict[str, float] = {}
    suite = unittest.TestSuite(
        [_TimedModuleSuite(name, groups[name], timings) for name in selected_groups]
    )
    result = unittest.TextTestRunner(verbosity=2).run(suite)

    if timings:
        print(format_timing_summary(timings), flush=True)

    if args.record_timings:
        if result.wasSuccessful():
            updated = dict(weights) if shard_total > 1 else {}
            for name, elapsed in timings.items():
                if not name.startswith(("__loader__:", "__case__:")):
                    updated[name] = elapsed
            save_weights(weights_path, updated)
            print(
                f"Recorded timings for {len(timings)} modules to {weights_path}.",
                flush=True,
            )
        else:
            print(
                f"Skipping weights update for {weights_path} because tests failed.",
                file=sys.stderr,
                flush=True,
            )

    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())

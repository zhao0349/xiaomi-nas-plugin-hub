"""Unit tests for scripts/run_unittest_shard.py and tests/shard_weights.json."""

from __future__ import annotations

import io
import json
import math
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

from scripts import run_unittest_shard as shard_runner

REPO_ROOT = Path(__file__).resolve().parents[1]


class _FakeTest:
    def __init__(self, test_id: str, module_name: str = "test_fake") -> None:
        self._test_id = test_id
        self.__class__ = type("FakeCase", (_FakeTest,), {"__module__": module_name})

    def id(self) -> str:
        return self._test_id


def _make_groups(counts: dict[str, int]) -> tuple[dict[str, list[object]], list[str]]:
    groups: dict[str, list[object]] = {}
    ids: list[str] = []
    for mod, count in counts.items():
        tests = [_FakeTest(f"{mod}.Case.test_{idx}", mod) for idx in range(count)]
        groups[mod] = tests
        ids.extend(t.id() for t in tests)
    return groups, ids


class RunUnittestShardTest(unittest.TestCase):
    def test_lpt_partitioning_balances_loads_and_respects_shard1_offset(self) -> None:
        groups, discovered_ids = _make_groups(
            {
                "test_a": 1,
                "test_b": 1,
                "test_c": 1,
                "test_d": 1,
                "test_e": 1,
                "test_f": 1,
            }
        )
        weights = {
            "test_a": 40.0,
            "test_b": 38.0,
            "test_c": 36.0,
            "test_d": 35.0,
            "test_e": 4.0,
            "test_f": 2.0,
        }

        buckets, loads = shard_runner.partition_groups(
            groups,
            discovered_ids,
            shard_total=4,
            weights=weights,
        )

        # Default shard 1 offset is 2.0s, so the heaviest module goes to shard 2 first.
        self.assertEqual(buckets[1][0], "test_a")
        self.assertEqual(buckets[2][0], "test_b")
        self.assertEqual(buckets[3][0], "test_c")
        self.assertEqual(buckets[0][0], "test_d")
        self.assertEqual(sorted(sum(buckets, [])), sorted(groups))
        self.assertLessEqual(max(loads) - min(loads), 3.0)

        # Explicit zero offset restores shard 1 receiving the heaviest module first.
        zero_buckets, _ = shard_runner.partition_groups(
            groups,
            discovered_ids,
            shard_total=4,
            weights=weights,
            shard1_offset=0.0,
        )
        self.assertEqual(zero_buckets[0][0], "test_a")

    def test_unlisted_module_uses_constant_fallback_independent_of_test_count(self) -> None:
        groups, discovered_ids = _make_groups(
            {
                "test_many_fast": 80,
                "test_small": 2,
            }
        )
        _, loads = shard_runner.partition_groups(
            groups,
            discovered_ids,
            shard_total=2,
            weights={},
            shard1_offset=0.0,
            fallback_weight=2.0,
        )
        self.assertEqual(loads, [2.0, 2.0])

    def test_partition_completeness_validation_rejects_mismatch(self) -> None:
        groups, discovered_ids = _make_groups({"test_a": 2, "test_b": 1})
        with self.assertRaises(SystemExit) as ctx:
            shard_runner.partition_groups(
                groups,
                discovered_ids[:-1],
                shard_total=2,
                weights={"test_a": 1.0, "test_b": 1.0},
            )
        self.assertIn("Shard partition ID mismatch", str(ctx.exception))

    def test_load_weights_tolerates_missing_invalid_and_stale_entries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            self.assertEqual(shard_runner.load_weights(tmp_dir / "missing.json"), {})

            bad_json = tmp_dir / "bad.json"
            bad_json.write_text("{not-json", encoding="utf-8")
            with redirect_stderr(io.StringIO()) as err_buf:
                self.assertEqual(shard_runner.load_weights(bad_json), {})
            self.assertIn("could not read shard weights", err_buf.getvalue())

            mixed = tmp_dir / "mixed.json"
            mixed.write_text(
                json.dumps(
                    {
                        "test_valid": 12.5,
                        "test_int": 3,
                        "test_zero": 0,
                        "test_neg": -1.5,
                        "test_bool": True,
                        "test_str": "4.0",
                        "test_deleted_module": 9.9,
                    }
                ),
                encoding="utf-8",
            )
            loaded = shard_runner.load_weights(mixed)
            self.assertEqual(
                loaded,
                {
                    "test_valid": 12.5,
                    "test_int": 3.0,
                    "test_deleted_module": 9.9,
                },
            )

            # Stale key in weights does not break partitioning of active modules.
            groups, discovered_ids = _make_groups({"test_valid": 1})
            buckets, _ = shard_runner.partition_groups(
                groups,
                discovered_ids,
                shard_total=2,
                weights=loaded,
            )
            self.assertEqual(sorted(sum(buckets, [])), ["test_valid"])

    def test_record_timings_writes_sorted_json_and_preserves_partial_shard_merge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            test_dir = tmp_dir / "sample_tests"
            test_dir.mkdir()
            (test_dir / "test_zeta.py").write_text(
                "import unittest\n"
                "class ZetaTest(unittest.TestCase):\n"
                "    def test_ok(self):\n"
                "        self.assertTrue(True)\n",
                encoding="utf-8",
            )
            (test_dir / "test_alpha.py").write_text(
                "import unittest\n"
                "class AlphaTest(unittest.TestCase):\n"
                "    def test_ok(self):\n"
                "        self.assertEqual(1 + 1, 2)\n",
                encoding="utf-8",
            )
            weights_file = tmp_dir / "weights.json"
            env = {k: v for k, v in os.environ.items() if k not in {"SHARD_INDEX", "SHARD_TOTAL"}}

            proc = subprocess.run(
                [
                    sys.executable,
                    "-X",
                    "utf8",
                    str(REPO_ROOT / "scripts" / "run_unittest_shard.py"),
                    "--start-dir",
                    str(test_dir),
                    "--weights-file",
                    str(weights_file),
                    "--record-timings",
                ],
                cwd=REPO_ROOT,
                env=env,
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertIn("Module timings (2 groups", proc.stdout)
            self.assertIn("Recorded timings for 2 modules", proc.stdout)

            raw_text = weights_file.read_text(encoding="utf-8")
            self.assertTrue(raw_text.endswith("\n"))
            data = json.loads(raw_text)
            self.assertEqual(list(data.keys()), ["test_alpha", "test_zeta"])
            for value in data.values():
                self.assertIsInstance(value, float)
                self.assertGreater(value, 0.0)

            # Partial shard merge keeps entries from other shards intact.
            weights_file.write_text(
                json.dumps({"test_alpha": 9.99, "test_other_shard": 5.55, "test_zeta": 8.88}) + "\n",
                encoding="utf-8",
            )
            subprocess.run(
                [
                    sys.executable,
                    "-X",
                    "utf8",
                    str(REPO_ROOT / "scripts" / "run_unittest_shard.py"),
                    "--start-dir",
                    str(test_dir),
                    "--weights-file",
                    str(weights_file),
                    "--shard-index",
                    "1",
                    "--shard-total",
                    "2",
                    "--record-timings",
                ],
                cwd=REPO_ROOT,
                env=env,
                check=True,
                capture_output=True,
                text=True,
            )
            merged = json.loads(weights_file.read_text(encoding="utf-8"))
            self.assertEqual(merged["test_other_shard"], 5.55)
            self.assertEqual(list(merged.keys()), sorted(merged.keys()))

    def test_discover_groups_requires_frontend_build_gate_exclusion_under_tests(self) -> None:
        fake_suite = [_FakeTest("test_alpha.Case.test_ok", "test_alpha")]
        with mock.patch.object(unittest.TestLoader, "discover", return_value=fake_suite):
            with self.assertRaises(SystemExit) as ctx:
                shard_runner.discover_groups("tests")
        self.assertIn("test_frontend_build_gate", str(ctx.exception))

    def test_repo_manifest_and_ci_workflow_contract(self) -> None:
        manifest_path = REPO_ROOT / "tests" / "shard_weights.json"
        raw_text = manifest_path.read_text(encoding="utf-8")
        self.assertTrue(raw_text.endswith("\n"), "tests/shard_weights.json must end with a newline")
        manifest = json.loads(raw_text)
        self.assertIsInstance(manifest, dict)
        self.assertGreaterEqual(len(manifest), 77)
        self.assertEqual(list(manifest.keys()), sorted(manifest.keys()))
        for key, value in manifest.items():
            self.assertIsInstance(key, str)
            self.assertIsInstance(value, (int, float))
            self.assertNotIsInstance(value, bool)
            self.assertTrue(math.isfinite(value) and value > 0)

        ci_text = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertIn("python3 -X utf8 scripts/run_unittest_shard.py", ci_text)
        self.assertNotIn("SLOW_MODULE_WEIGHTS", ci_text)
        self.assertNotIn('$RUNNER_TEMP/run_unittest_shard.py', ci_text)


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

from scripts import check_refactor_gate as gate


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


class RefactorGateTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self._tmp.name)
        _git(self.repo, "init", "-b", "main")
        _git(self.repo, "config", "user.name", "Test Bot")
        _git(self.repo, "config", "user.email", "test@example.com")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write(self, rel: str, content: str | bytes) -> None:
        target = self.repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            target.write_bytes(content)
        else:
            target.write_text(content, encoding="utf-8")

    def _commit(self, msg: str) -> str:
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-m", msg)
        return _git(self.repo, "rev-parse", "HEAD")

    def _lines(self, count: int, prefix: str = "x = ") -> str:
        return "".join(f"{prefix}{i}\n" for i in range(count))

    def test_new_files_and_category_limits(self) -> None:
        self._write("README.md", "# Base\n")
        base = self._commit("base")

        self._write("hub/small.py", self._lines(100))
        self._write("tests/test_small.py", self._lines(800))
        self._write("docs/guide.md", self._lines(500, prefix="line "))
        self._write("adapters/nvr/patches/fix.patch", self._lines(1000, prefix="+line "))
        ok_commit = self._commit("within limits")
        self.assertEqual(gate.evaluate_refs(self.repo, base, ok_commit), [])

        self._write("hub/too_long.py", self._lines(1001))
        self._write("tests/test_too_long.py", self._lines(801))
        self._write("docs/too_long.md", self._lines(501, prefix="line "))
        bad_commit = self._commit("over limits")
        errors = gate.evaluate_refs(self.repo, base, bad_commit)
        self.assertEqual(len(errors), 3)
        self.assertTrue(any("hub/too_long.py" in e for e in errors))
        self.assertTrue(any("tests/test_too_long.py" in e for e in errors))
        self.assertTrue(any("docs/too_long.md" in e for e in errors))

    def test_oversized_ratchet_shrink_grow_minify_and_permanent_reset(self) -> None:
        self._write("hub/big.py", self._lines(1200))
        base = self._commit("base oversized")

        # Shrinking both lines and bytes passes.
        self._write("hub/big.py", self._lines(1150))
        shrunk = self._commit("shrink")
        self.assertEqual(gate.evaluate_refs(self.repo, base, shrunk), [])

        # Growing lines fails.
        self._write("hub/big.py", self._lines(1201))
        grown_lines = self._commit("grow lines")
        errors = gate.evaluate_refs(self.repo, base, grown_lines)
        self.assertTrue(any("hub/big.py" in e and "lines 1200 -> 1201" in e for e in errors))

        # Minifying onto fewer lines while exceeding 64 KiB fails on bytes.
        self._write("hub/big.py", "a = '" + ("x" * 70000) + "'\n")
        minified = self._commit("minified bytes")
        errors = gate.evaluate_refs(self.repo, base, minified)
        self.assertTrue(any("hub/big.py" in e and "bytes" in e for e in errors))

        # Drop below default limits -> default limit applies permanently on next commit.
        self._write("hub/big.py", self._lines(950))
        below_default = self._commit("below default")
        self.assertEqual(gate.evaluate_refs(self.repo, base, below_default), [])

        self._write("hub/big.py", self._lines(1001))
        regrown = self._commit("regrow past default")
        errors = gate.evaluate_refs(self.repo, below_default, regrown)
        self.assertTrue(any("hub/big.py" in e and "allowed <= 1000" in e for e in errors))

    def test_stacked_changes_cumulatively_exceeding_limits_fail(self) -> None:
        self._write("hub/mod.py", self._lines(900))
        base = self._commit("base 900")

        self._write("hub/mod.py", self._lines(960))
        first = self._commit("first +60")
        self.assertEqual(gate.evaluate_refs(self.repo, base, first), [])

        self._write("hub/mod.py", self._lines(1020))
        second = self._commit("second +60")
        errors = gate.evaluate_refs(self.repo, base, second)
        self.assertTrue(any("hub/mod.py" in e and "lines 900 -> 1020" in e for e in errors))

    def test_rename_of_oversized_file_is_blocked_normal_rename_passes(self) -> None:
        self._write("hub/legacy.py", self._lines(1200))
        self._write("tests/test_big.py", self._lines(900))
        self._write("hub/small.py", self._lines(50))
        base = self._commit("base")

        # Renaming a normal file passes.
        _git(self.repo, "mv", "hub/small.py", "hub/small_renamed.py")
        ok_rename = self._commit("rename small")
        self.assertEqual(gate.evaluate_refs(self.repo, base, ok_rename), [])

        # Renaming an oversized file to evade baseline fails.
        _git(self.repo, "mv", "hub/legacy.py", "hub/legacy_moved.py")
        bad_rename = self._commit("rename oversized")
        errors = gate.evaluate_refs(self.repo, ok_rename, bad_rename)
        self.assertTrue(any("Rename of oversized file blocked" in e and "hub/legacy_moved.py" in e for e in errors))

        # Renaming an oversized test (900 > 800) to a production path (limit 1000) is also blocked.
        _git(self.repo, "mv", "tests/test_big.py", "hub/disguised_test.py")
        bad_reclass = self._commit("rename test to prod")
        errors = gate.evaluate_refs(self.repo, bad_rename, bad_reclass)
        self.assertTrue(any("Rename of oversized file blocked" in e and "hub/disguised_test.py" in e for e in errors))

    def test_exclusions_only_cover_declared_generated_lock_and_vendored_files(self) -> None:
        self._write("README.md", "# Base\n")
        base = self._commit("base")

        # Excluded generated Vite outputs, lockfiles, licenses, and upstream ViBe code pass.
        self._write("hub/web/styles.css", self._lines(2000, prefix="/* css */ "))
        self._write("adapters/dockerctl/ui/styles.css", self._lines(1500, prefix="/* css */ "))
        self._write("adapters/dockerctl/ui/assets/dockerctl.js", "a" * 80000 + "\n")
        self._write("adapters/nvr/ui/assets/chunks/hls-1234.js", "b" * 80000 + "\n")
        self._write("package-lock.json", self._lines(3000, prefix="{} // "))
        self._write("scripts/nvr-motion-eval/vibe/vibe.c", self._lines(1500, prefix="// "))
        self._write("adapters/webdav/licenses/NOTICE.txt", self._lines(2000, prefix="notice "))
        self._write("adapters/songloft/licenses/MIOT-THIRD-PARTY-NOTICES.txt", self._lines(2000, prefix="notice "))
        self._write("adapters/nvr/licenses/GO-DEPENDENCIES.txt", self._lines(2000, prefix="dep "))
        self._write("adapters/songloft/licenses/LICENSE.Songloft", self._lines(1200, prefix="lic "))
        self._write("companion/pcbackup/licenses/CPython-incorporated.rst", self._lines(1200, prefix="rst "))
        self._write("scripts/nvr-motion-eval/licenses/annotation-AGPL-3.0.txt", self._lines(1200, prefix="agpl "))
        excluded_ok = self._commit("excluded generated")
        self.assertEqual(gate.evaluate_refs(self.repo, base, excluded_ok), [])

        # Hand-authored files under hub/web, adapters/*/ui, and maintained docs under licenses/ are enforced.
        self._write("hub/web/app.js", self._lines(1001, prefix="// "))
        self._write("adapters/dockerctl/ui/custom.js", self._lines(1001, prefix="// "))
        self._write("adapters/songloft/licenses/BUILD.md", self._lines(501, prefix="doc "))
        handwritten_bad = self._commit("handwritten ui and build doc")
        errors = gate.evaluate_refs(self.repo, excluded_ok, handwritten_bad)
        self.assertEqual(len(errors), 3)
        self.assertTrue(any("hub/web/app.js" in e for e in errors))
        self.assertTrue(any("adapters/dockerctl/ui/custom.js" in e for e in errors))
        self.assertTrue(any("adapters/songloft/licenses/BUILD.md" in e and "limit 500" in e for e in errors))

    def test_vite_built_plugins_match_vite_config_and_non_vite_adapters_are_measured(self) -> None:
        vite_text = (gate.REPO_ROOT / "vite.config.mts").read_text(encoding="utf-8")
        plugins_block = re.search(r"const plugins\s*=\s*\[(.*?)\];", vite_text, flags=re.S)
        self.assertIsNotNone(plugins_block, "Could not locate const plugins in vite.config.mts")
        assert plugins_block is not None
        vite_plugins = frozenset(re.findall(r'["\']([^"\']+)["\']', plugins_block.group(1)))
        self.assertEqual(gate.VITE_BUILT_PLUGINS, vite_plugins)

        # Synthetic non-Vite standalone adapter CSS/JS must remain subject to line and byte limits.
        self._write("README.md", "# Base\n")
        base = self._commit("base")

        synthetic_css = "".join(f".rule-{i:04d} {{ color: #112233; padding: 12px 16px; margin: 4px 8px; display: block; }}\n" for i in range(1001))
        self.assertGreater(len(synthetic_css.encode("utf-8")), gate.DEFAULT_MAX_BYTES)
        self.assertFalse(gate.is_excluded_path("adapters/standalone/ui/styles.css"))
        self.assertFalse(gate.is_excluded_path("adapters/standalone/ui/theme-init.js"))
        self.assertFalse(gate.is_excluded_path("adapters/standalone/ui/assets/standalone.js"))

        self._write("adapters/standalone/ui/styles.css", synthetic_css)
        self._write("adapters/standalone/ui/assets/standalone.js", self._lines(1001, prefix="// "))
        self._write("adapters/standalone/ui/theme-init.js", self._lines(1001, prefix="// "))
        bad = self._commit("non-vite adapter handwritten assets")
        errors = gate.evaluate_refs(self.repo, base, bad)
        self.assertEqual(len(errors), 3)
        self.assertTrue(any("adapters/standalone/ui/styles.css" in e and "lines 1001 > limit 1000" in e and "bytes" in e for e in errors))
        self.assertTrue(any("adapters/standalone/ui/assets/standalone.js" in e for e in errors))
        self.assertTrue(any("adapters/standalone/ui/theme-init.js" in e for e in errors))

    def test_first_parent_chain_preserves_tightened_intermediate_baseline(self) -> None:
        self._write("hub/big.py", self._lines(1200))
        base = self._commit("base 1200")

        # Commit 1 shrinks below default 1000-line limit, permanently tightening the baseline.
        self._write("hub/big.py", self._lines(950))
        c1 = self._commit("shrink to 950")

        # Commit 2 grows back to 1100 in the same push batch.
        self._write("hub/big.py", self._lines(1100))
        c2 = self._commit("regrow to 1100")

        # Endpoint-only comparison misses the tightened intermediate baseline, while first-parent chain catches it.
        self.assertEqual(gate.evaluate_refs(self.repo, base, c2), [])
        chain_errors = gate.evaluate_first_parent_chain(self.repo, base, c2)
        self.assertEqual(len(chain_errors), 1)
        self.assertIn("hub/big.py", chain_errors[0])
        self.assertIn("lines 950 -> 1100 (allowed <= 1000)", chain_errors[0])

        # Monotonically shrinking multi-commit push passes first-parent chain check.
        _git(self.repo, "checkout", "-B", "monotonic-ok", base)
        self._write("hub/big.py", self._lines(1050))
        self._commit("shrink to 1050")
        self._write("hub/big.py", self._lines(950))
        ok_tip = self._commit("shrink to 950")
        self.assertEqual(gate.evaluate_first_parent_chain(self.repo, base, ok_tip), [])

        # Merge commit on first-parent chain compares against its first parent only.
        _git(self.repo, "checkout", "-B", "side", ok_tip)
        self._write("hub/side.py", self._lines(1100))
        self._commit("side temporary oversized")
        self._write("hub/side.py", self._lines(200))
        side_tip = self._commit("side cleaned up")
        _git(self.repo, "checkout", "monotonic-ok")
        _git(self.repo, "merge", "--no-ff", side_tip, "-m", "merge side")
        merged_tip = _git(self.repo, "rev-parse", "HEAD")
        self.assertEqual(gate.evaluate_first_parent_chain(self.repo, base, merged_tip), [])

    def test_hub_services_new_file_and_import_boundary_ratchet(self) -> None:
        self._write("hub/__init__.py", "")
        self._write("hub/log_utils.py", "def log(): pass\n")
        self._write("hub/security.py", "def sec(): pass\n")
        self._write("hub/installer.py", "from hub import deploy\n")
        self._write("hub/deploy.py", "from hub import installer\n")
        self._write("hub/alpha.py", "X = 1\n")
        self._write("hub/beta.py", "Y = 2\n")
        self._write("hub/services/__init__.py", "")
        self._write("hub/services/legacy_a.py", "A = 1\n")
        self._write("hub/services/legacy_b.py", "B = 2\n")
        self._write("adapters/foo/runtime/server.py", "from hub import log_utils, security\n")
        self._write("adapters/foo/spec.json", json.dumps({"vendorModules": ["hub/log_utils.py", "hub/services/legacy_a.py"]}))
        self._write("adapters/bar/runtime/server.py", "from hub import log_utils\n")
        base = self._commit("base graph")

        # 1. Adding a new file under hub/services/ is blocked.
        self._write("hub/services/new_plugin.py", "Z = 3\n")
        c1 = self._commit("new hub service")
        errors = gate.evaluate_refs(self.repo, base, c1)
        self.assertTrue(any("Forbidden new file under hub/services/: hub/services/new_plugin.py" in e for e in errors))

        # 2. Adding a new hub/ circular import cycle is blocked.
        _git(self.repo, "checkout", "-B", "cycle-test", base)
        self._write("hub/alpha.py", "from hub import beta\n")
        self._write("hub/beta.py", "from hub import alpha\n")
        c2 = self._commit("new cycle")
        errors = gate.evaluate_refs(self.repo, base, c2)
        self.assertTrue(any("New circular import edge inside hub/: hub/alpha.py -> hub/beta.py" in e for e in errors))
        self.assertTrue(any("New circular import edge inside hub/: hub/beta.py -> hub/alpha.py" in e for e in errors))

        # 3. Swapping one forbidden vendorModules edge for another is blocked.
        _git(self.repo, "checkout", "-B", "swap-test", base)
        self._write("adapters/foo/spec.json", json.dumps({"vendorModules": ["hub/log_utils.py", "hub/services/legacy_b.py"]}))
        c3 = self._commit("swap vendorModules")
        errors = gate.evaluate_refs(self.repo, base, c3)
        self.assertTrue(
            any("Forbidden new vendorModules edge: adapters/foo/spec.json -> hub/services/legacy_b.py" in e for e in errors)
        )

        # 4. Cross-plugin AST import and Hub -> plugin import are blocked.
        _git(self.repo, "checkout", "-B", "cross-test", base)
        self._write("adapters/bar/runtime/server.py", "from adapters.foo.runtime import server\n")
        self._write("hub/alpha.py", "from hub.services import legacy_a\n")
        c4 = self._commit("cross and hub-to-plugin")
        errors = gate.evaluate_refs(self.repo, base, c4)
        self.assertTrue(any("adapters/bar/runtime/server.py -> adapters/foo/runtime/server.py" in e for e in errors))
        self.assertTrue(any("hub/alpha.py -> hub/services/legacy_a.py" in e for e in errors))

        # 5. Breaking an existing cycle and removing a forbidden edge passes.
        _git(self.repo, "checkout", "-B", "cleanup-test", base)
        self._write("hub/deploy.py", "X = 1\n")
        self._write("adapters/foo/spec.json", json.dumps({"vendorModules": ["hub/log_utils.py"]}))
        c5 = self._commit("cleanup")
        self.assertEqual(gate.evaluate_refs(self.repo, base, c5), [])

    def test_exceptions_read_from_base_and_reject_self_serving_updates(self) -> None:
        self._write("scripts/refactor_gate_exceptions.json", json.dumps({"version": 1, "exceptions": {}}))
        self._write("hub/target.py", self._lines(100))
        base = self._commit("base")

        # Self-serving PR: adds exception and grows hub/target.py in the same change -> rejected.
        self._write(
            "scripts/refactor_gate_exceptions.json",
            json.dumps({
                "version": 1,
                "exceptions": {
                    "hub/target.py": {"max_lines": 1500, "max_bytes": 90000, "reason": "self-exempt"}
                },
            }),
        )
        self._write("hub/target.py", self._lines(1200))
        self_serving = self._commit("self serving")
        errors = gate.evaluate_refs(self.repo, base, self_serving)
        self.assertTrue(any("Self-serving exception rejected" in e for e in errors))
        self.assertTrue(any("Size ratchet failed for hub/target.py" in e for e in errors))

        # Wildcard exception is rejected.
        _git(self.repo, "checkout", "-B", "wildcard-test", base)
        self._write(
            "scripts/refactor_gate_exceptions.json",
            json.dumps({
                "version": 1,
                "exceptions": {"hub/*.py": {"max_lines": 1500, "reason": "too broad"}},
            }),
        )
        wildcard = self._commit("wildcard")
        errors = gate.evaluate_refs(self.repo, base, wildcard)
        self.assertTrue(any("wildcard" in e.lower() for e in errors))

        # Dedicated policy-only commit passes, and subsequent commit honors base exception.
        _git(self.repo, "checkout", "-B", "policy-test", base)
        self._write(
            "scripts/refactor_gate_exceptions.json",
            json.dumps({
                "version": 1,
                "exceptions": {
                    "hub/target.py": {"max_lines": 1300, "max_bytes": 90000, "reason": "maintainer approved"}
                },
            }),
        )
        policy_commit = self._commit("dedicated policy")
        self.assertEqual(gate.evaluate_refs(self.repo, base, policy_commit), [])

        self._write("hub/target.py", self._lines(1250))
        followup_ok = self._commit("within base exception")
        self.assertEqual(gate.evaluate_refs(self.repo, policy_commit, followup_ok), [])

    def test_first_parent_chain_enforces_batch_level_exception_governance(self) -> None:
        self._write("scripts/refactor_gate_exceptions.json", json.dumps({"version": 1, "exceptions": {}}))
        self._write("hub/target.py", self._lines(100))
        base = self._commit("base")

        # 1. Split self-exemption across two commits in one refactor push batch:
        #    commit 1 adds exception, commit 2 grows hub/target.py -> rejected by batch policy & size ratchet.
        self._write(
            "scripts/refactor_gate_exceptions.json",
            json.dumps({
                "version": 1,
                "exceptions": {
                    "hub/target.py": {"max_lines": 1500, "max_bytes": 90000, "reason": "batch self-exempt"}
                },
            }),
        )
        self._commit("c1 add exception")
        self._write("hub/target.py", self._lines(1200))
        split_tip = self._commit("c2 grow target")
        errors = gate.evaluate_first_parent_chain(self.repo, base, split_tip)
        self.assertTrue(any("Size ratchet failed for hub/target.py" in e for e in errors))
        self.assertTrue(any("Self-serving exception rejected" in e and "hub/target.py" in e for e in errors))

        # 2. Reverse-order split self-exemption (commit 1 edits target within limits, commit 2 adds exception) -> rejected.
        _git(self.repo, "checkout", "-B", "reverse-split", base)
        self._write("hub/target.py", self._lines(120))
        self._commit("c1 edit target")
        self._write(
            "scripts/refactor_gate_exceptions.json",
            json.dumps({
                "version": 1,
                "exceptions": {
                    "hub/target.py": {"max_lines": 1500, "max_bytes": 90000, "reason": "reverse self-exempt"}
                },
            }),
        )
        reverse_tip = self._commit("c2 add exception")
        errors = gate.evaluate_first_parent_chain(self.repo, base, reverse_tip)
        self.assertTrue(any("Self-serving exception rejected" in e and "hub/target.py" in e for e in errors))

        # 3. Separate policy-only push passes, and a subsequent multi-commit push honors the base-approved exception.
        _git(self.repo, "checkout", "-B", "approved-policy", base)
        self._write(
            "scripts/refactor_gate_exceptions.json",
            json.dumps({
                "version": 1,
                "exceptions": {
                    "hub/target.py": {"max_lines": 1300, "max_bytes": 90000, "reason": "maintainer approved"}
                },
            }),
        )
        policy_tip = self._commit("dedicated policy push")
        self.assertEqual(gate.evaluate_first_parent_chain(self.repo, base, policy_tip), [])

        self._write("hub/target.py", self._lines(1150))
        self._commit("c1 within approved exception")
        self._write("hub/target.py", self._lines(1250))
        code_tip = self._commit("c2 within approved exception")
        self.assertEqual(gate.evaluate_first_parent_chain(self.repo, policy_tip, code_tip), [])

    def test_shared_runtime_family_boundaries_and_unique_adapter_packages(self) -> None:
        self._write("hub/__init__.py", "")
        self._write("hub/log_utils.py", "def log(): pass\n")
        self._write("hub/operations.py", "def op(): pass\n")
        self._write("hub/security.py", "class LanAuthManager: pass\n")
        self._write("hub/server.py", "X = 1\n")
        self._write("shared/__init__.py", "")
        self._write("shared/plugin_runtime/__init__.py", "")
        self._write("shared/plugin_runtime/sandbox.py", "from hub import log_utils\n")
        self._write("shared/plugin_families/__init__.py", "")
        self._write("shared/plugin_families/cloudsync/__init__.py", "")
        self._write("shared/plugin_families/cloudsync/engine.py", "from shared.plugin_runtime import sandbox\n")
        self._write("shared/plugin_families/downloader/__init__.py", "")
        self._write("shared/plugin_families/downloader/engine.py", "from hub import operations\n")
        self._write("adapters/115sync/runtime/xmhub_115sync/__init__.py", "")
        self._write("adapters/115sync/runtime/xmhub_115sync/app.py", "from shared.plugin_families.cloudsync import engine\n")
        self._write("adapters/115sync/spec.json", json.dumps({
            "vendorModules": ["shared/plugin_runtime/sandbox.py", "shared/plugin_families/cloudsync/engine.py"]
        }))
        self._write("adapters/dockerctl/runtime/xmhub_dockerctl/__init__.py", "")
        self._write("adapters/dockerctl/runtime/xmhub_dockerctl/app.py", "from hub import operations\n")
        base = self._commit("base shared layout")
        self.assertEqual(gate.evaluate_refs(self.repo, base, base), [])

        # 1. Valid shared/plugin_runtime and registered family imports pass.
        self._write("adapters/115sync/runtime/xmhub_115sync/app.py",
                    "from shared.plugin_runtime import sandbox\nfrom shared.plugin_families.cloudsync import engine\n")
        self._write("adapters/dockerctl/spec.json", json.dumps({
            "vendorModules": ["shared/plugin_runtime/sandbox.py", "hub/root_approval.py"]
        }))
        ok_commit = self._commit("valid shared edges")
        self.assertEqual(gate.evaluate_refs(self.repo, base, ok_commit), [])

        # 2. shared/plugin_runtime importing Hub-private hub/security.py is blocked.
        _git(self.repo, "checkout", "-B", "bad-runtime", base)
        self._write("shared/plugin_runtime/sandbox.py", "from hub import security\n")
        c_rt = self._commit("runtime imports private hub")
        errors = gate.evaluate_refs(self.repo, base, c_rt)
        self.assertTrue(any("shared/plugin_runtime/sandbox.py -> hub/security.py" in e for e in errors))

        # 3. Non-member plugin importing/vendoring a family, and Hub importing a family, are blocked.
        _git(self.repo, "checkout", "-B", "bad-family", base)
        self._write("adapters/dockerctl/runtime/xmhub_dockerctl/app.py", "from shared.plugin_families.cloudsync import engine\n")
        self._write("adapters/dockerctl/spec.json", json.dumps({"vendorModules": ["shared/plugin_families/downloader/engine.py"]}))
        self._write("hub/server.py", "from shared.plugin_families.cloudsync import engine\n")
        c_fam = self._commit("forbidden family edges")
        errors = gate.evaluate_refs(self.repo, base, c_fam)
        self.assertTrue(any("adapters/dockerctl/runtime/xmhub_dockerctl/app.py -> shared/plugin_families/cloudsync/engine.py" in e for e in errors))
        self.assertTrue(any("adapters/dockerctl/spec.json -> shared/plugin_families/downloader/engine.py" in e for e in errors))
        self.assertTrue(any("hub/server.py -> shared/plugin_families/cloudsync/engine.py" in e for e in errors))

        # 4. Cross-plugin import via unique package name xmhub_115sync is statically caught.
        _git(self.repo, "checkout", "-B", "bad-pkg", base)
        self._write("adapters/dockerctl/runtime/xmhub_dockerctl/app.py", "import xmhub_115sync.app\n")
        c_pkg = self._commit("cross plugin unique pkg")
        errors = gate.evaluate_refs(self.repo, base, c_pkg)
        self.assertTrue(any("adapters/dockerctl/runtime/xmhub_dockerctl/app.py -> adapters/115sync/runtime/xmhub_115sync/app.py" in e for e in errors))

        # 5. New adapter dependency on hub/security.py remains blocked.
        _git(self.repo, "checkout", "-B", "bad-sec", base)
        self._write("adapters/dockerctl/runtime/xmhub_dockerctl/app.py", "from hub import security\n")
        c_sec = self._commit("adapter imports hub.security")
        errors = gate.evaluate_refs(self.repo, base, c_sec)
        self.assertTrue(any("adapters/dockerctl/runtime/xmhub_dockerctl/app.py -> hub/security.py" in e for e in errors))


if __name__ == "__main__":
    unittest.main()

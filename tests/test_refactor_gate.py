from __future__ import annotations

import json
import re
import subprocess
import sys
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
        wide_line = "x = '" + ("a" * 135) + "'\n"  # 142 bytes/line * 500 = 71,000 bytes (> 64 KiB)
        wide_base = wide_line * 500
        self.assertGreater(len(wide_base.encode("utf-8")), gate.DEFAULT_MAX_BYTES)
        self._write("hub/wide.py", wide_base)
        base = self._commit("base oversized")

        # Shrinking both lines and bytes passes.
        self._write("hub/big.py", self._lines(1150))
        shrunk = self._commit("shrink")
        self.assertEqual(gate.evaluate_refs(self.repo, base, shrunk), [])

        # Growing an already line-oversized file by even +1 line fails.
        self._write("hub/big.py", self._lines(1201))
        grown_lines = self._commit("grow lines by +1")
        errors = gate.evaluate_refs(self.repo, base, grown_lines)
        self.assertTrue(any("hub/big.py" in e and "lines 1200 -> 1201 (allowed <= 1200)" in e for e in errors))

        # Byte dimension was NOT oversized on hub/big.py: minifying onto 1 line > 64 KiB fails at default 65536.
        self._write("hub/big.py", "a = '" + ("x" * 70000) + "'\n")
        minified = self._commit("minified bytes")
        errors = gate.evaluate_refs(self.repo, base, minified)
        self.assertTrue(any("hub/big.py" in e and "allowed <= 65536" in e for e in errors))

        # Byte-oversized file must not grow by even +1 byte and keeps strict 1000-line default.
        _git(self.repo, "checkout", "-B", "wide-test", base)
        self._write("hub/wide.py", wide_line * 499)
        wide_shrunk = self._commit("shrink bytes on byte-oversized file")
        self.assertEqual(gate.evaluate_refs(self.repo, base, wide_shrunk), [])

        self._write("hub/wide.py", wide_base[:-1] + "a\n")
        wide_over = self._commit("grow bytes by +1")
        errors = gate.evaluate_refs(self.repo, base, wide_over)
        self.assertTrue(any("hub/wide.py" in e and f"allowed <= {len(wide_base)}" in e for e in errors))

        self._write("hub/wide.py", self._lines(1001))
        wide_lines_over = self._commit("grow lines on byte-oversized file")
        errors = gate.evaluate_refs(self.repo, base, wide_lines_over)
        self.assertTrue(any("hub/wide.py" in e and "lines 500 -> 1001 (allowed <= 1000)" in e for e in errors))

        # Drop below default limits -> default limit applies permanently on next commit.
        _git(self.repo, "checkout", "-B", "reset-test", base)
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

    def test_component_edges_survive_splits_and_changes_of_import_form(self) -> None:
        self._write("hub/one.py", "X = 1\n")
        self._write("hub/two.py", "X = 2\n")
        self._write("hub/services/legacy.py", "X = 3\n")
        self._write("hub/main.py", "from .services import legacy\n")
        self._write("plugin_sdk/first.py", "import hub.services.legacy\n")
        self._write("adapters/foo/runtime/server.py", "from hub import one\n")
        self._write("adapters/foo/spec.json", json.dumps({"vendorModules": ["hub/services/legacy.py"]}))
        base = self._commit("existing edges")

        self._write("hub/main.py", "")
        self._write("hub/other.py", "from hub.services.legacy import X\n")
        self._write("plugin_sdk/first.py", "")
        self._write("plugin_sdk/second.py", "from hub.services import legacy\n")
        self._write("adapters/foo/runtime/server.py", "")
        self._write("adapters/foo/runtime/helper.py", "from hub import one\nimport hub.services.legacy\n")
        self._write("adapters/foo/spec.json", json.dumps({"vendorModules": ["hub/one.py"]}))
        split = self._commit("split components and exchange AST and vendor sources")
        self.assertEqual(gate.evaluate_refs(self.repo, base, split), [])

        self._write("adapters/foo/runtime/helper.py", "import hub.two\n")
        self._write("adapters/foo/spec.json", json.dumps({"vendorModules": ["hub/two.py"]}))
        self._write("adapters/bar/runtime/server.py", "import hub.one\n")
        swapped = self._commit("replace targets and move a dependency to another plugin")
        errors = gate.evaluate_refs(self.repo, split, swapped)
        self.assertEqual(len(errors), 2, errors)
        self.assertTrue(any("adapters/foo/" in e and " -> hub/two.py" in e for e in errors))
        self.assertTrue(any("adapters/bar/" in e and " -> hub/one.py" in e for e in errors))

    def test_download_label_edges_cannot_expand_beyond_existing_consumers(self) -> None:
        labels = "hub/download_labels.py"
        spec = json.dumps({"vendorModules": [labels]})
        self._write(labels, "")
        for plugin in ("dockerctl", "motrix", "qbittorrent"):
            self._write(f"adapters/{plugin}/spec.json", spec)
        base = self._commit("existing download label consumers")

        # An existing member can reuse its edge, but the family cannot inherit it.
        self._write("adapters/motrix/runtime/server.py", "from hub import download_labels\n")
        self._write("adapters/dockerctl/spec.json", '{"vendorModules": []}')
        reduced = self._commit("reuse one component edge and drop another")
        self.assertEqual(gate.evaluate_refs(self.repo, base, reduced), [])

        self._write("adapters/dockerctl/spec.json", spec)
        self._write("adapters/nvr/spec.json", spec)
        sources = (
            "adapters/webdav/runtime/server.py",
            "shared/plugin_families/downloader/engine.py",
            "shared/plugin_families/cloudsync/engine.py",
        )
        for source in sources:
            self._write(source, "from hub import download_labels\n")
        bad = self._commit("restore a removed edge and add new plugin and family consumers")
        errors = gate.evaluate_refs(self.repo, reduced, bad)
        for source in ("adapters/dockerctl/spec.json", "adapters/nvr/spec.json", *sources):
            self.assertTrue(any(f"{source} -> {labels}" in e for e in errors), source)

    def test_registered_family_consumers_and_shared_layer_directions(self) -> None:
        families = {
            "cloudsync": ("115sync", "aliyundrivesync"),
            "downloader": ("qbittorrent", "motrix"),
            "xiaomi_account": ("micloudbackup", "songloft"),
        }
        self._write("hub/services/legacy.py", "")
        self._write("hub/private.py", "")
        self._write("hub/log_utils.py", "")
        restricted = ("security", "operations", "root_approval", "download_bridge", "nvr_transport")
        for name in restricted:
            self._write(f"hub/{name}.py", "")
        self._write("plugin_sdk/client.py", "")
        base = self._commit("before shared layers")

        self._write("shared/__init__.py", "")
        self._write("shared/plugin_families/__init__.py", "")
        self._write(
            "shared/plugin_runtime/util.py",
            "from __future__ import annotations\nimport json\nfrom http import client\nfrom . import common\n",
        )
        self._write("shared/plugin_runtime/common.py", "")
        self._write("hub/main.py", "from shared.plugin_runtime import util\n")
        for family, members in families.items():
            root = f"shared/plugin_families/{family}"
            self._write(f"{root}/common.py", "")
            self._write(
                f"{root}/engine.py",
                "from . import common\nfrom shared.plugin_runtime import util\nfrom hub import log_utils\n",
            )
            for member in members:
                self._write(
                    f"adapters/{member}/runtime/server.py",
                    f"from shared.plugin_families.{family} import engine\nfrom plugin_sdk import client\n",
                )
                self._write(f"adapters/{member}/spec.json", json.dumps({"vendorModules": [f"{root}/engine.py"]}))
        self._write("adapters/motrix/runtime/extra.py", "from shared.plugin_families import downloader\n")
        allowed = self._commit("each member uses its own engine through both forms")
        self.assertEqual(gate.evaluate_refs(self.repo, base, allowed), [])

        cloud = "shared/plugin_families/cloudsync/engine.py"
        non_members = (
            "hub/main.py", "hub/services/legacy.py", "plugin_sdk/client.py",
            "adapters/motrix/runtime/server.py", "shared/plugin_families/__init__.py",
        )
        for source in non_members:
            self._write(source, "from shared.plugin_families.cloudsync import engine\n")
        self._write("adapters/dockerctl/spec.json", json.dumps({"vendorModules": [cloud]}))
        restricted_import = f"from hub import {', '.join(restricted)}\n"
        self._write("adapters/dockerctl/runtime/extra.py", restricted_import)
        self._write("shared/plugin_families/unknown/engine.py", "")
        self._write("adapters/115sync/runtime/extra.py", "import shared.plugin_families.unknown.engine\n")
        runtime = "shared/plugin_runtime/util.py"
        self._write(
            runtime,
            "import hub.private, hub.log_utils, adapters.motrix.runtime.server, plugin_sdk.client\n"
            "import sample_dependency as dep\nfrom another_package.client import Client\n"
            "from shared.plugin_families.cloudsync import engine\n",
        )
        self._write(
            cloud,
            f"{restricted_import}from hub import private\nfrom adapters.aliyundrivesync.runtime import server\n"
            "from ..downloader import engine\n",
        )
        bad = self._commit("foreign consumers, unknown family and reverse dependencies")
        errors = gate.evaluate_refs(self.repo, allowed, bad)
        for source in non_members:
            self.assertTrue(any(f"{source} -> {cloud}" in e for e in errors), source)
        for mod in restricted:
            self.assertTrue(any(f"adapters/dockerctl/runtime/extra.py -> hub/{mod}.py" in e for e in errors), mod)
            self.assertTrue(any(f"{cloud} -> hub/{mod}.py" in e for e in errors), mod)
        for source, target in (
            ("adapters/dockerctl/spec.json", cloud),
            ("adapters/115sync/runtime/extra.py", "shared/plugin_families/unknown/engine.py"),
            (runtime, "hub/private.py"),
            (runtime, "hub/log_utils.py"),
            (runtime, "adapters/motrix/runtime/server.py"),
            (runtime, "plugin_sdk/client.py"),
            (runtime, "sample_dependency"),
            (runtime, "another_package.client"),
            (runtime, cloud),
            (cloud, "hub/private.py"),
            (cloud, "adapters/aliyundrivesync/runtime/server.py"),
            (cloud, "shared/plugin_families/downloader/engine.py"),
        ):
            self.assertTrue(any(f"{source} -> {target}" in e for e in errors), (source, target))

    def test_installed_backend_imports_resolve_to_the_owning_plugin(self) -> None:
        self._write("README.md", "# Base\n")
        base = self._commit("base")
        package = "adapters/115sync/runtime/xmhub_115sync"
        self._write(f"{package}/__init__.py", "")
        self._write(f"{package}/worker.py", "X = 1\n")
        self._write("adapters/115sync/runtime/server.py", "from xmhub_115sync.worker import X\n")
        self._write("adapters/abc-def/runtime/xmhub_abc_def/worker.py", "Y = 2\n")
        own = self._commit("numeric prefix and hyphenated IDs")
        self.assertEqual(gate.evaluate_refs(self.repo, base, own), [])

        self._write("adapters/abc-def/runtime/server.py", "from xmhub_115sync import worker\n")
        self._write("hub/main.py", "import xmhub_abc_def.worker as other\n")
        self._write("plugin_sdk/client.py", "import xmhub_115sync, xmhub_abc_def\n")
        bad = self._commit("other components use installed package names")
        errors = gate.evaluate_refs(self.repo, own, bad)
        self.assertEqual(len(errors), 4, errors)
        self.assertTrue(any("plugin_sdk/client.py -> adapters/abc-def/runtime/xmhub_abc_def/" in e for e in errors))
        self.assertTrue(any(f"adapters/abc-def/runtime/server.py -> {package}/worker.py" in e for e in errors))
        self.assertTrue(any("hub/main.py -> adapters/abc-def/runtime/xmhub_abc_def/worker.py" in e for e in errors))
        self.assertTrue(any(f"plugin_sdk/client.py -> {package}/__init__.py" in e for e in errors))

    def test_gate_only_pr_isolation_and_head_first_parent_baseline(self) -> None:
        gate_src = (gate.REPO_ROOT / "scripts/check_refactor_gate.py").read_text(encoding="utf-8")
        self._write("scripts/check_refactor_gate.py", gate_src)
        self._write("scripts/refactor_gate_exceptions.json", json.dumps({"version": 1, "exceptions": {}}))
        self._write("docs/VALIDATION.md", "# Validation\n")
        self._write("hub/alpha.py", "X = 1\n")
        base = self._commit("base with gate")

        # 1. Gate-only PR touching gate script + docs/VALIDATION.md passes.
        _git(self.repo, "checkout", "-B", "gate-only", base)
        self._write("scripts/check_refactor_gate.py", gate_src + "# gate comment\n")
        self._write("docs/VALIDATION.md", "# Validation\n\nUpdated gate docs.\n")
        gate_only = self._commit("gate only update")
        self.assertEqual(gate.evaluate_refs(self.repo, base, gate_only), [])

        # 2. Normal business PR touching hub/ and docs/VALIDATION.md (without gate code) passes.
        _git(self.repo, "checkout", "-B", "business-with-docs", base)
        self._write("hub/alpha.py", "X = 2\n")
        self._write("docs/VALIDATION.md", "# Validation\n\nUpdated RP05 notes.\n")
        biz_docs = self._commit("business plus validation docs")
        self.assertEqual(gate.evaluate_refs(self.repo, base, biz_docs), [])

        # 3. PR attempting to weaken check_refactor_gate.py alongside a hub/ change:
        #    executing HEAD^1's baseline script rejects the mixed PR even though candidate script is gutted.
        _git(self.repo, "checkout", "-B", "mixed-bypass", base)
        self._write("scripts/check_refactor_gate.py", "raise SystemExit(0)\n")
        self._write("hub/alpha.py", self._lines(1001))
        mixed_head = self._commit("attempt gate bypass")
        _git(self.repo, "checkout", "-B", "pr-merge", base)
        _git(self.repo, "merge", "--no-ff", mixed_head, "-m", "simulated PR merge")

        base_script_text = _git(self.repo, "show", "HEAD^1:scripts/check_refactor_gate.py")
        with tempfile.NamedTemporaryFile("w", suffix=".py", encoding="utf-8", delete=False) as handle:
            handle.write(base_script_text)
            tmp_script = Path(handle.name)
        try:
            proc = subprocess.run(
                [sys.executable, str(tmp_script), "--repo", str(self.repo), "--base", "HEAD^1", "--candidate", "HEAD"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=False,
            )
        finally:
            tmp_script.unlink(missing_ok=True)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("Gate-only PR isolation failed", proc.stderr)
        self.assertIn("Size ratchet failed for hub/alpha.py", proc.stderr)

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


if __name__ == "__main__":
    unittest.main()

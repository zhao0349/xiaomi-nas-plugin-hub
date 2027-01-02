"""Unit tests for R1 shared/plugin_runtime and shared/plugin_families contracts."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

import shared.plugin_families as plugin_families
import shared.plugin_runtime as plugin_runtime
from scripts import build_catalog, check_refactor_gate, verify_release

REPO_ROOT = Path(__file__).resolve().parents[1]

HUB_PRIVATE_LAN_AUTH_SYMBOLS = (
    "LoginRateLimiter",
    "BoundedRevocationStore",
    "LanAuthManager",
    "load_or_create_plugin_secret",
    "derive_domain_key",
)


class SharedPluginRuntimeContractTest(unittest.TestCase):
    def test_zero_hub_private_lan_auth_exported_in_shared_plugin_runtime(self) -> None:
        exported = set(plugin_runtime.__all__) | set(dir(plugin_runtime))
        for sym in HUB_PRIVATE_LAN_AUTH_SYMBOLS:
            self.assertNotIn(sym, exported, f"Hub-private LAN auth symbol {sym!r} must not be exported in shared/plugin_runtime")
        for py in sorted((REPO_ROOT / "shared" / "plugin_runtime").glob("*.py")):
            text = py.read_text(encoding="utf-8")
            for sym in HUB_PRIVATE_LAN_AUTH_SYMBOLS:
                self.assertNotIn(f"class {sym}", text, f"{sym} must stay in hub/security.py, not {py}")
                self.assertNotIn(f"def {sym}", text, f"{sym} must stay in hub/security.py, not {py}")

    def test_adapter_package_naming_is_deterministic_and_valid_for_all_plugins(self) -> None:
        seen: set[str] = set()
        self.assertEqual(plugin_runtime.adapter_package_name("115sync"), "xmhub_115sync")
        for plugin_id in build_catalog.ALL_PLUGIN_IDS:
            pkg = plugin_runtime.adapter_package_name(plugin_id)
            self.assertTrue(pkg.isidentifier(), f"{plugin_id} -> {pkg!r} is not a valid Python identifier")
            self.assertEqual(pkg, f"xmhub_{plugin_id.replace('-', '_')}")
            self.assertNotIn(pkg, seen)
            seen.add(pkg)
        with self.assertRaises(ValueError):
            plugin_runtime.adapter_package_name("../evil")

    def test_registered_plugin_families_stay_in_sync(self) -> None:
        self.assertEqual(plugin_families.REGISTERED_PLUGIN_FAMILIES, check_refactor_gate.PLUGIN_FAMILY_MEMBERS)
        self.assertEqual(plugin_families.REGISTERED_PLUGIN_FAMILIES, build_catalog.REGISTERED_PLUGIN_FAMILIES)
        self.assertEqual(set(plugin_families.REGISTERED_PLUGIN_FAMILIES), {"cloudsync", "downloader", "xiaomi_account"})

    def test_nvr_spec_does_not_vendor_dead_hub_operations(self) -> None:
        spec = json.loads((REPO_ROOT / "adapters" / "nvr" / "spec.json").read_text(encoding="utf-8"))
        self.assertNotIn("hub/operations.py", spec.get("vendorModules", []))

    def test_build_catalog_vendor_module_validation(self) -> None:
        # Allowed paths: hub/, shared/plugin_runtime/, and registered member's shared/plugin_families/<family>/
        self.assertEqual(
            build_catalog._resolve_allowed_vendor_root("hub/log_utils.py", Path("hub/log_utils.py"), "dockerctl"),
            (REPO_ROOT / "hub").resolve(),
        )
        self.assertEqual(
            build_catalog._resolve_allowed_vendor_root(
                "shared/plugin_runtime/sandbox.py",
                Path("shared/plugin_runtime/sandbox.py"),
                "dockerctl",
            ),
            (REPO_ROOT / "shared" / "plugin_runtime").resolve(),
        )
        self.assertEqual(
            build_catalog._resolve_allowed_vendor_root(
                "shared/plugin_families/cloudsync/engine.py",
                Path("shared/plugin_families/cloudsync/engine.py"),
                "115sync",
            ),
            (REPO_ROOT / "shared" / "plugin_families" / "cloudsync").resolve(),
        )

        # Rejected: non-member plugin, unregistered family, arbitrary directory, non-.py
        with self.assertRaises(RuntimeError):
            build_catalog._resolve_allowed_vendor_root(
                "shared/plugin_families/cloudsync/engine.py",
                Path("shared/plugin_families/cloudsync/engine.py"),
                "dockerctl",
            )
        with self.assertRaises(RuntimeError):
            build_catalog._resolve_allowed_vendor_root(
                "shared/plugin_families/unknown/engine.py",
                Path("shared/plugin_families/unknown/engine.py"),
                "115sync",
            )
        with self.assertRaises(RuntimeError):
            build_catalog._resolve_allowed_vendor_root("scripts/build_catalog.py", Path("scripts/build_catalog.py"), "dockerctl")
        with self.assertRaises(RuntimeError):
            build_catalog._resolve_allowed_vendor_root("shared/plugin_runtime/data.json", Path("shared/plugin_runtime/data.json"), "dockerctl")

        # Symlink segment rejection
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real = root / "real.py"
            real.write_text("X = 1\n", encoding="utf-8")
            link_dir = root / "shared" / "plugin_runtime"
            link_dir.mkdir(parents=True)
            link_file = link_dir / "linked.py"
            if hasattr(os, "symlink"):
                os.symlink(real, link_file)
                with self.assertRaises(RuntimeError):
                    build_catalog._ensure_no_symlink_segments(root, Path("shared/plugin_runtime/linked.py"))

        # Test paths in spec.runtime are rejected
        self.assertTrue(build_catalog._is_test_runtime_path(Path("tests/test_sample.py")))
        self.assertTrue(build_catalog._is_test_runtime_path(Path("runtime/test_sample.py")))
        self.assertFalse(build_catalog._is_test_runtime_path(Path("runtime/xmhub_dockerctl/app.py")))

    def test_verify_release_smoke_import_runs_without_vendor_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stage = Path(tmp)
            runtime = stage / "runtime"
            runtime.mkdir(parents=True)
            # Without runtime/_vendor, a valid standalone server.py passes isolated python -I smoke import.
            (runtime / "server.py").write_text("VALUE = 42\n", encoding="utf-8")
            verify_release._smoke_verify_vendored_runtime(stage, "standalone.bundle.zip", REPO_ROOT)

            # Without runtime/_vendor, a broken server.py MUST fail instead of being silently skipped.
            (runtime / "server.py").write_text("import nonexistent_r1_module_xyz\n", encoding="utf-8")
            with self.assertRaises(verify_release.VerificationError):
                verify_release._smoke_verify_vendored_runtime(stage, "broken.bundle.zip", REPO_ROOT)

    def test_safe_child_path_and_diagnostics_state_lookup_reject_traversal(self) -> None:
        from hub import diagnostics

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "state"
            base.mkdir(parents=True)
            self.assertEqual(plugin_runtime.safe_child_path(base, "dockerctl.json"), base / "dockerctl.json")
            for bad in ("", ".", "..", "../escape.json", "a/b.json", "a\\b.json", "bad\x00.json"):
                with self.assertRaises(plugin_runtime.SecurityBoundaryError):
                    plugin_runtime.safe_child_path(base, bad)

            # _read_states_readonly must reject traversal plugin_id values cleanly
            root = Path(tmp) / "nas"
            state_dir = root / "data" / "plugin" / "plugin-hub" / "state"
            state_dir.mkdir(parents=True)
            (root / "data" / "plugin" / "plugin-hub" / "secret.json").write_text('{"managed": true}', encoding="utf-8")
            self.assertEqual(diagnostics._read_states_readonly(root, "u10001", "../secret"), {})


if __name__ == "__main__":
    unittest.main()

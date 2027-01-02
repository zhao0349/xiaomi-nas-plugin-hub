"""Tests for the R0/R1 dependency-direction boundary gate."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from scripts.check_dependency_boundaries import (
    SHARED_PLUGIN_RUNTIME_ALLOWLIST,
    check_repository,
)


class DependencyBoundariesTest(unittest.TestCase):
    def test_repository_passes_dependency_boundary_gate(self) -> None:
        self.assertEqual(check_repository(), [])

    def test_gate_rejects_hub_private_vendor_module_and_reverse_imports(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rt_dir = root / "shared" / "plugin_runtime"
            rt_dir.mkdir(parents=True)
            (root / "shared" / "__init__.py").write_text("", encoding="utf-8")
            (rt_dir / "__init__.py").write_text("", encoding="utf-8")
            for rel in SHARED_PLUGIN_RUNTIME_ALLOWLIST:
                (root / rel).write_text("VALUE = 1\n", encoding="utf-8")
            # Inject a reverse import from shared/plugin_runtime into hub.
            (rt_dir / "security.py").write_text("import hub.lan_auth\n", encoding="utf-8")

            adapter = root / "adapters" / "sample"
            (adapter / "runtime").mkdir(parents=True)
            (adapter / "spec.json").write_text(
                json.dumps(
                    {
                        "id": "sample",
                        "vendorModules": ["hub/lan_auth.py"],
                    }
                ),
                encoding="utf-8",
            )
            (adapter / "runtime" / "server.py").write_text(
                "from hub.server import HubServer\n",
                encoding="utf-8",
            )

            errors = check_repository(root)
            joined = "\n".join(errors)
            self.assertIn("must not import 'hub.lan_auth'", joined)
            self.assertIn("disallowed vendorModules entry 'hub/lan_auth.py'", joined)
            self.assertIn("adapter runtime must not import Hub-private module 'hub.server'", joined)

    def test_generic_staging_dir_rule_replaces_hardcoded_pcbackup_name(self) -> None:
        from shared.plugin_runtime.file_safety import (
            RESERVED_INTERNAL_DIR_NAMES,
            is_reserved_internal_dir_name,
        )

        self.assertNotIn(".xiaomi-pcbackup-staging", RESERVED_INTERNAL_DIR_NAMES)
        self.assertTrue(is_reserved_internal_dir_name(".xiaomi-pcbackup-staging"))
        self.assertTrue(is_reserved_internal_dir_name(".xiaomi-custom-staging"))
        self.assertFalse(is_reserved_internal_dir_name("photos"))
        self.assertFalse(is_reserved_internal_dir_name(".xiaomi-other"))

    def test_render_nginx_is_manifest_driven_for_media_relay_and_route_timeouts(self) -> None:
        from hub.native_entry import render_nginx

        nvr_manifest = json.loads(
            (Path(__file__).resolve().parents[1] / "adapters" / "nvr" / "spec.json").read_text(encoding="utf-8")
        )
        without_nvr = render_nginx("u10001", manifests=[])
        self.assertNotIn("/media/", without_nvr)
        self.assertNotIn("/api/recordings/prepare-download", without_nvr)
        self.assertNotIn("xiaomi_nvr_media_session", without_nvr)

        with_nvr = render_nginx("u10001", manifests=[nvr_manifest])
        self.assertIn("^/plugin/u?10001/(?:pluginhub/apps/nvr|xmhubnvr)/media/", with_nvr)
        self.assertIn("^/plugin/u?10001/(?:pluginhub/apps/nvr|xmhubnvr)/api/recordings/prepare-download$", with_nvr)
        self.assertIn('Cookie "xiaomi_nvr_media_session=$cookie_xiaomi_nvr_media_session";', with_nvr)

    def test_hub_restore_template_has_no_hardcoded_plugin_units_and_derives_before(self) -> None:
        from hub.installer import DEFAULT_HUB_RESTORE_TEMPLATE, HubInstaller

        repo_root = Path(__file__).resolve().parents[1]
        service_tpl = (repo_root / "adapters" / "hub-restore" / "xiaomi-plugin-hub-restore.service").read_text(
            encoding="utf-8"
        )
        for text in (DEFAULT_HUB_RESTORE_TEMPLATE, service_tpl):
            self.assertIn("Before=nginx.service\n", text)
            for hardcoded in ("dockerctl", "pcbackup", "motrix", "qbittorrent", "nvr", "webdav", "songloft"):
                self.assertNotIn(hardcoded, text)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inst = HubInstaller(
                root / "catalog",
                root / "pub.pem",
                "u10001",
                root=root / "nas",
                execute_system=False,
            )
            inst._deploy_hub_restore_runtime("op-empty")
            unit_path = root / "nas" / "etc" / "systemd" / "system" / "xiaomi-plugin-hub-restore.service"
            self.assertIn("Before=nginx.service\n", unit_path.read_text(encoding="utf-8"))

            inst._deploy_hub_restore_runtime(
                "op-demo",
                pending_manifest={
                    "id": "demo",
                    "service": "xiaomi-demo.service",
                    "lifecycle": {"bootRestoreBefore": True},
                },
            )
            self.assertIn(
                "Before=nginx.service xiaomi-demo.service\n",
                unit_path.read_text(encoding="utf-8"),
            )


if __name__ == "__main__":
    unittest.main()

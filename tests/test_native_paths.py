"""Regression tests for the pure data/text/format leaf module hub.native_paths."""

from __future__ import annotations

import ast
import re
import unittest
from pathlib import Path

from hub import native_entry, native_paths


class NativePathsTest(unittest.TestCase):
    def test_hub_log_dir_and_settings_path_default_and_isolated_root(self) -> None:
        self.assertEqual(native_paths.hub_log_dir(), Path("/data/plugin/plugin-hub/logs"))
        self.assertEqual(
            native_paths.hub_log_settings_path(),
            Path("/data/plugin/plugin-hub/security/log-settings.json"),
        )

        isolated = Path("/tmp/nas-root")
        self.assertEqual(
            native_paths.hub_log_dir(isolated),
            isolated / "data" / "plugin" / "plugin-hub" / "logs",
        )
        self.assertEqual(
            native_paths.hub_log_settings_path(isolated),
            isolated / "data" / "plugin" / "plugin-hub" / "security" / "log-settings.json",
        )

    def test_norm_uid_normalizes_numeric_and_preserves_other_values(self) -> None:
        self.assertEqual(native_paths._norm_uid("10001"), "u10001")
        self.assertEqual(native_paths._norm_uid("u10001"), "u10001")
        self.assertEqual(native_paths._norm_uid("  12345  "), "u12345")
        self.assertEqual(native_paths._norm_uid("admin"), "admin")
        self.assertEqual(native_paths._norm_uid(""), "")
        self.assertEqual(native_paths._norm_uid(None), "")

    def test_socket_bridge_enabled_and_socket_path_resolution(self) -> None:
        self.assertTrue(native_paths.socket_bridge_enabled({"id": "dockerctl", "firstPartySocketBridge": True}))
        self.assertTrue(native_paths.socket_bridge_enabled({"id": "sensorhub", "entry": {"type": "unix-http"}}))
        self.assertFalse(native_paths.socket_bridge_enabled({"id": "sensorhub", "entry": {"type": "static"}}))
        self.assertFalse(native_paths.socket_bridge_enabled({"id": "../bad", "firstPartySocketBridge": True}))
        self.assertFalse(native_paths.socket_bridge_enabled({"id": None, "firstPartySocketBridge": True}))

        self.assertEqual(
            native_paths.plugin_socket_path("dockerctl"),
            "/run/xiaomi-dockerctl/http.sock",
        )
        self.assertEqual(
            native_paths.plugin_socket_path("sensorhub", {"id": "sensorhub", "entry": {"type": "unix-http"}}),
            "/run/xmhub-sensorhub/http.sock",
        )
        with self.assertRaises(ValueError):
            native_paths.plugin_socket_path("../escape")

    def test_plugin_projection_key_and_constants(self) -> None:
        self.assertEqual(native_paths.plugin_projection_key("dockerctl"), "xmhubdockerctl")
        self.assertIsNone(native_paths.plugin_projection_key("dockerctl", {"id": "webdav"}))
        self.assertEqual(native_paths.PROJECTION_KEY_TO_APP_ID["xmhubdockerctl"], "dockerctl")
        self.assertEqual(native_paths.NATIVE_PROJECTION_PREFIX, "xmhub")
        self.assertEqual(native_paths.NATIVE_PROJECTION_FILE, Path("/data/plugin/plugin-hub/native-projections.json"))
        self.assertEqual(native_paths.WEBAPP_PROXY_SOCKET, "/run/xiaomi-plugin-hub/webapp-proxy.sock")
        self.assertTrue(re.fullmatch(native_paths.EXTERNAL_PROJECTION_PATTERN, "xmhubapp12001"))
        self.assertTrue(re.fullmatch(native_paths.WEB_APP_PROJECTION_PATTERN, "xmhubweb12001"))

    def test_build_plugin_projection_descriptor_formats_fields_and_tags(self) -> None:
        manifest = {
            "id": "sensorhub",
            "name": "Sensor Hub " + "x" * 50,
            "version": "1.2.3+beta 1",
            "pluginId": 13042,
            "port": 9412,
            "summary": "S" * 250,
            "entry": {"type": "unix-http"},
            "paths": {"iconName": "sensorhub.png"},
            "registry": {"info": {"tags": ["monitoring", "  ", "tools"]}},
            "extension": {"author": "Community Dev"},
        }
        desc = native_paths.build_plugin_projection_descriptor(manifest)
        self.assertEqual(desc["status"], "running")
        self.assertEqual(desc["icon"], "/icon/sensorhub.png?v=1.2.3%2Bbeta%201")
        self.assertEqual(len(desc["frontend"]["title"]), 40)
        self.assertEqual(len(desc["frontend"]["desc"]), 120)
        self.assertEqual(desc["frontend"]["sortid"], 13042)
        self.assertEqual(desc["info"]["plugin"], "xmhubapp13042")
        self.assertEqual(desc["info"]["port"], "9412")
        self.assertEqual(desc["info"]["tags"], ["monitoring", "tools", "community"])
        self.assertEqual(len(desc["info"]["desc"]), 200)
        self.assertEqual(desc["info"]["developer"], "Community Dev")
        self.assertEqual(desc["info"]["ext"], {"admin": True, "packageId": "sensorhub"})

        with self.assertRaises(ValueError):
            native_paths.build_plugin_projection_descriptor({"id": "sensorhub"})

    def test_native_paths_remains_a_pure_leaf_without_compat_reexports(self) -> None:
        source_path = Path(native_paths.__file__)
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        hub_imports: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level > 0:
                hub_imports.add(node.module or "")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "hub" or alias.name.startswith("hub."):
                        hub_imports.add(alias.name)
        self.assertEqual(hub_imports, {"manifest"})

        # Unused-by-native_entry helpers must not be re-exported as a compat forwarding layer.
        for removed_name in (
            "hub_log_dir",
            "hub_log_settings_path",
            "NATIVE_PROJECTION_PREFIX",
            "NATIVE_PROJECTION_FILE",
        ):
            self.assertFalse(
                hasattr(native_entry, removed_name),
                f"hub.native_entry should not re-export {removed_name}",
            )


if __name__ == "__main__":
    unittest.main()

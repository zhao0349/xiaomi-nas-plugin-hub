"""Hub installer external-entry sanitization, redeploy repair, logging, and service-control tests."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

import hub.installer as installer_mod
from hub.installer import (
    HubError,
    HubInstaller,
)
from tests._helpers import (
    build_sample_catalog,
)


class HubExternalAndEntryMissingTest(unittest.TestCase):
    """Pillow-free tests for external overwrite protection, entryUrl safety, and community_only repair detection."""

    def test_external_entry_url_sanitization_lan_hiding_and_install_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            cat_dir, pub_key, _ = build_sample_catalog(
                work, "webdav", "0.1.0", 12011, 19011, first_party_socket_bridge=True
            )
            nas_root = work / "nas"
            inst = HubInstaller(cat_dir, pub_key, user_id="u10001", root=nas_root, execute_system=False)
            inst.hub_root.mkdir(parents=True, exist_ok=True)
            (inst.hub_root / "native-access.json").write_text(
                json.dumps({"user_id": "u10001", "allowed_users": ["u10001"]}), encoding="utf-8"
            )
            self.assertTrue(inst.community_only)

            reg_path = nas_root / "data/plugin/u10001.list"
            reg_path.parent.mkdir(parents=True, exist_ok=True)
            original_entry = {
                "status": "running",
                "install": True,
                "enable": True,
                "info": {"plugin": "webdav", "name": "External Bridge App", "id": 12011, "version": "0.0.9"},
                "frontend": {"url": "/plugin/{uid}/webdav/custom/"},
            }
            reg_path.write_text(
                json.dumps(
                    {
                        "webdav": original_entry,
                        "mi_system_tool": {"status": "running", "install": True, "info": {"id": 1001, "name": "内置服务", "system": True}},
                        "third_party_tool": {"status": "running", "install": True, "info": {"id": 1002, "name": "第三方工具", "system": False}},
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            catalog_res = inst.catalog_status()
            official_map = {item["id"]: item for item in catalog_res["officialApps"]}
            self.assertEqual(official_map["mi_system_tool"]["system"], True)
            self.assertEqual(official_map["third_party_tool"]["system"], False)
            native_pkg = next(p for p in catalog_res["packages"] if p["id"] == "webdav")
            self.assertEqual(native_pkg["status"], "external")
            self.assertFalse(native_pkg["managed"])
            self.assertEqual(native_pkg["entryUrl"], "/plugin/10001/webdav/custom/")
            self.assertNotIn("/pluginhub/apps/", native_pkg["entryUrl"])

            for prefix in ("", "/"):
                lan_pkg = next(p for p in inst.catalog_status(market_prefix=prefix)["packages"] if p["id"] == "webdav")
                self.assertEqual(lan_pkg["status"], "external")
                self.assertIsNone(lan_pkg["entryUrl"])

            info = inst.plugin_info("webdav")
            self.assertEqual((info["status"], info["managed"]), ("external", False))

            with self.assertRaises(HubError) as ctx:
                inst.install("webdav")
            self.assertEqual((ctx.exception.code, ctx.exception.status_code), ("PLUGIN_RESOURCE_CONFLICT", 409))
            self.assertEqual(inst.registry.load()["webdav"], original_entry)

            for unsafe_url in (
                "https://evil.example/webdav",
                "//evil.example/webdav",
                "/plugin/../etc/passwd",
                "javascript:alert(1)",
                "/\\evil",
            ):
                bad_entry = json.loads(json.dumps(original_entry))
                bad_entry["frontend"] = {"url": unsafe_url}
                reg_path.write_text(json.dumps({"webdav": bad_entry}, ensure_ascii=False), encoding="utf-8")
                pkg_fallback = next(p for p in inst.catalog_status()["packages"] if p["id"] == "webdav")
                self.assertEqual(pkg_fallback["status"], "external")
                self.assertEqual(pkg_fallback["entryUrl"], "/plugin/10001/webdav/", unsafe_url)

            # A registry record explicitly flagged uninstalled must not block installation as external.
            uninstalled_entry = json.loads(json.dumps(original_entry))
            uninstalled_entry["status"] = "not_installed"
            uninstalled_entry["install"] = False
            reg_path.write_text(json.dumps({"webdav": uninstalled_entry}, ensure_ascii=False), encoding="utf-8")
            pkg_not_installed = next(p for p in inst.catalog_status()["packages"] if p["id"] == "webdav")
            self.assertEqual(pkg_not_installed["status"], "not_installed")
            self.assertTrue(inst.install("webdav")["ok"])
            pkg_after = next(p for p in inst.catalog_status()["packages"] if p["id"] == "webdav")
            self.assertEqual(pkg_after["status"], "installed")

    def test_community_only_missing_deployment_files_and_redeploy_repair(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            cat_dir, pub_key, _ = build_sample_catalog(
                work, "dockerctl", "0.1.0", 12012, 19012, first_party_socket_bridge=True
            )
            nas_root = work / "nas"
            inst = HubInstaller(cat_dir, pub_key, user_id="u10001", root=nas_root, execute_system=False)
            self.assertFalse(inst.community_only)

            # Legacy non-community_only mode preserves registry-missing entry_missing behavior.
            self.assertTrue(inst.install("dockerctl")["ok"])
            self.assertEqual(next(p for p in inst.catalog_status()["packages"] if p["id"] == "dockerctl")["status"], "installed")
            inst.registry.remove_plugin("dockerctl")
            legacy_em = next(p for p in inst.catalog_status()["packages"] if p["id"] == "dockerctl")
            self.assertEqual(
                (legacy_em["status"], legacy_em["statusLabel"], legacy_em["entryUrl"]),
                ("entry_missing", "客户端入口已移除", None),
            )
            self.assertEqual(inst.plugin_info("dockerctl")["statusLabel"], "客户端入口已移除")
            self.assertTrue(inst.install("dockerctl")["ok"])

            # Modern community_only mode detects missing current dir (or broken symlink) and systemd unit.
            inst.registry.remove_plugin("dockerctl")
            inst.hub_root.mkdir(parents=True, exist_ok=True)
            (inst.hub_root / "native-access.json").write_text(
                json.dumps({"user_id": "u10001", "allowed_users": ["u10001"]}), encoding="utf-8"
            )
            self.assertTrue(inst.community_only)

            ok_pkg = next(p for p in inst.catalog_status()["packages"] if p["id"] == "dockerctl")
            self.assertEqual(ok_pkg["status"], "installed")
            self.assertEqual(ok_pkg["entryUrl"], "/plugin/10001/pluginhub/apps/dockerctl/index.html#/")

            current_path = nas_root / "data/plugin/dockerctl/current"
            installer_mod._remove_path(current_path)
            missing_dir_pkg = next(p for p in inst.catalog_status()["packages"] if p["id"] == "dockerctl")
            self.assertEqual(
                (missing_dir_pkg["status"], missing_dir_pkg["statusLabel"], missing_dir_pkg["entryUrl"], missing_dir_pkg["managed"]),
                ("entry_missing", "部署文件缺失", None, True),
            )
            self.assertEqual(
                (inst.plugin_info("dockerctl")["status"], inst.plugin_info("dockerctl")["statusLabel"]),
                ("entry_missing", "部署文件缺失"),
            )
            self.assertTrue(inst.install("dockerctl")["ok"])
            repaired_pkg = next(p for p in inst.catalog_status()["packages"] if p["id"] == "dockerctl")
            self.assertEqual(
                (repaired_pkg["status"], repaired_pkg["entryUrl"]),
                ("installed", "/plugin/10001/pluginhub/apps/dockerctl/index.html#/"),
            )

            if os.name == "posix":
                installer_mod._remove_path(current_path)
                current_path.symlink_to(work / "non-existent-release-target")
                broken_sym_pkg = next(p for p in inst.catalog_status()["packages"] if p["id"] == "dockerctl")
                self.assertEqual(
                    (broken_sym_pkg["status"], broken_sym_pkg["statusLabel"], broken_sym_pkg["entryUrl"]),
                    ("entry_missing", "部署文件缺失", None),
                )
                self.assertTrue(inst.install("dockerctl")["ok"])
                self.assertEqual(next(p for p in inst.catalog_status()["packages"] if p["id"] == "dockerctl")["status"], "installed")

            service_path = nas_root / "etc/systemd/system/xiaomi-dockerctl.service"
            installer_mod._remove_path(service_path)
            missing_svc_pkg = next(p for p in inst.catalog_status()["packages"] if p["id"] == "dockerctl")
            self.assertEqual(
                (missing_svc_pkg["status"], missing_svc_pkg["statusLabel"], missing_svc_pkg["entryUrl"]),
                ("entry_missing", "部署文件缺失", None),
            )
            self.assertTrue(inst.install("dockerctl")["ok"])
            self.assertTrue(service_path.is_file())
            self.assertEqual(next(p for p in inst.catalog_status()["packages"] if p["id"] == "dockerctl")["status"], "installed")



class HubInstallerLoggingCleanupTest(unittest.TestCase):
    """Verify plugin uninstall & clean-data log retention/removal contracts without PIL full catalog."""

    def test_managed_unit_log_settings_injection_preserves_explicit_log_environment(self) -> None:
        unit = "[Service]\nEnvironment=XMHUB_LOG_DIR=/custom/logs\nExecStart=/example\n"
        injected = installer_mod._inject_plugin_log_dir_env("dockerctl", unit)
        self.assertIn("Environment=XMHUB_LOG_SETTINGS_FILE=/data/plugin/plugin-hub/security/log-settings.json", injected)
        self.assertEqual(injected.count("XMHUB_LOG_DIR="), 1)
        self.assertIn("XMHUB_LOG_DIR=/custom/logs", injected)
        self.assertEqual(installer_mod._inject_plugin_log_dir_env("dockerctl", injected), injected)
        self.assertEqual(installer_mod._inject_plugin_log_dir_env("external", unit), unit)
        explicit = unit + "Environment=XMHUB_LOG_SETTINGS_FILE=/custom/settings.json\n"
        self.assertEqual(installer_mod._inject_plugin_log_dir_env("dockerctl", explicit), explicit)

    def test_uninstall_and_clean_uninstalled_data_log_cleanup_tiers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            cat_dir, pub_key, _fp = build_sample_catalog(work / "sample", plugin_id="dockerctl", version="1.0.0")
            root = work / "nas"
            root.mkdir()
            logs_dir = root / "data/plugin/plugin-hub/logs"
            logs_dir.mkdir(parents=True, exist_ok=True)
            inst = HubInstaller(
                catalog_dir=cat_dir,
                public_key=pub_key,
                user_id="u10001",
                root=root,
                execute_system=False,
            )

            # 1. clean_mode="none" and "config" preserve dockerctl.log* and keep cleanedPaths contract intact
            for mode in ("none", "config"):
                inst.install("dockerctl")
                unit_text = (root / "etc/systemd/system/xiaomi-dockerctl.service").read_text(encoding="utf-8")
                self.assertIn("Environment=XMHUB_LOG_DIR=/data/plugin/plugin-hub/logs", unit_text)
                self.assertIn("Environment=XMHUB_LOG_SETTINGS_FILE=/data/plugin/plugin-hub/security/log-settings.json", unit_text)
                (logs_dir / "dockerctl.log").write_text("warn line\n", encoding="utf-8")
                (logs_dir / "dockerctl.log.1").write_text("old warn\n", encoding="utf-8")
                (logs_dir / "hub.log").write_text("hub line\n", encoding="utf-8")
                res = inst.uninstall("dockerctl", clean_mode=mode)
                self.assertTrue(res["ok"])
                self.assertFalse(any("dockerctl.log" in p for p in res["cleanedPaths"]))
                self.assertTrue((logs_dir / "dockerctl.log").is_file())
                self.assertTrue((logs_dir / "dockerctl.log.1").is_file())
                self.assertTrue((logs_dir / "hub.log").is_file())

            # 2. clean_mode="all" on uninstall deletes dockerctl.log* while preserving hub.log
            inst.install("dockerctl")
            res_all = inst.uninstall("dockerctl", clean_mode="all")
            self.assertTrue(res_all["ok"])
            self.assertFalse((logs_dir / "dockerctl.log").exists())
            self.assertFalse((logs_dir / "dockerctl.log.1").exists())
            self.assertTrue((logs_dir / "hub.log").is_file())
            self.assertFalse(any("dockerctl.log" in p for p in res_all["cleanedPaths"]))

            # 3. clean_uninstalled_data(clean_mode="all") also deletes leftover dockerctl.log*
            (logs_dir / "dockerctl.log").write_text("residual warn\n", encoding="utf-8")
            (logs_dir / "dockerctl.log.1").write_text("residual old\n", encoding="utf-8")
            clean_res = inst.clean_uninstalled_data("dockerctl", clean_mode="all")
            self.assertTrue(clean_res["ok"])
            self.assertFalse((logs_dir / "dockerctl.log").exists())
            self.assertFalse((logs_dir / "dockerctl.log.1").exists())
            self.assertTrue((logs_dir / "hub.log").is_file())
            # A residual plugin cleanup must not remove the Hub log.
            inst.clean_uninstalled_data("hub", clean_mode="all")
            self.assertTrue((logs_dir / "hub.log").is_file())

    def test_run_cmd_resolves_nginx_and_wraps_oserror(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            cat_dir = work / "catalog"
            cat_dir.mkdir()
            pub_key = work / "pub.pem"
            pub_key.write_text("", encoding="ascii")
            root = work / "nas"
            root.mkdir()
            inst = HubInstaller(
                cat_dir,
                pub_key,
                "u10001",
                root=root,
                execute_system=True,
            )
            with patch.object(installer_mod, "_resolve_nginx_bin", return_value="/usr/sbin/nginx"), \
                    patch("hub.installer.subprocess.run", return_value=subprocess.CompletedProcess(["/usr/sbin/nginx", "-t"], 0, stdout="", stderr="")) as mock_run:
                inst._run_cmd(["nginx", "-t"])
            self.assertEqual(mock_run.call_args.args[0], ["/usr/sbin/nginx", "-t"])

            with patch.object(installer_mod, "_resolve_nginx_bin", return_value="nginx"), \
                    patch("hub.installer.subprocess.run", side_effect=FileNotFoundError(2, "No such file or directory", "nginx")):
                with self.assertRaises(HubError) as exc_ctx:
                    inst._run_cmd(["nginx", "-t"])
            self.assertIn("nginx failed:", str(exc_ctx.exception))

    def test_catalog_status_batches_service_checks_and_control_plugin_service(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            cat_dir, pub_key, _fp = build_sample_catalog(work / "sample", plugin_id="dockerctl", version="1.0.0")
            root = work / "nas"
            root.mkdir()
            inst = HubInstaller(
                catalog_dir=cat_dir,
                public_key=pub_key,
                user_id="u10001",
                root=root,
                execute_system=False,
            )
            self.assertTrue(inst.install("dockerctl")["ok"])
            # Add a second managed plugin state to verify batching across multiple managed plugins
            second_manifest = json.loads((inst.state_dir / "dockerctl.json").read_text(encoding="utf-8"))
            second_manifest["id"] = "webdav"
            second_manifest["manifest"]["id"] = "webdav"
            second_manifest["manifest"]["pluginId"] = 11009
            second_manifest["manifest"]["port"] = 18120
            second_manifest["manifest"]["name"] = "WebDAV"
            second_manifest["manifest"]["service"] = "xiaomi-webdav.service"
            second_manifest["manifest"]["paths"]["uiKey"] = "webdav"
            (inst.state_dir / "webdav.json").write_text(json.dumps(second_manifest), encoding="utf-8")
            inst.registry.publish_plugin(second_manifest["manifest"], "u10001", remove=False, expected=None)

            # 1. Batched systemctl is-active runs once for all managed plugins
            inst.execute_system = True
            seen_cmds: list[list[str]] = []

            def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
                seen_cmds.append(list(cmd))
                if cmd[:2] == ["systemctl", "is-active"]:
                    units = cmd[2:]
                    mapping = {
                        "xiaomi-dockerctl.service": "active",
                        "xiaomi-webdav.service": "failed",
                    }
                    lines = [mapping.get(u, "inactive") for u in units]
                    rc = 0 if all(v == "active" for v in lines) else 3
                    return subprocess.CompletedProcess(cmd, rc, stdout="\n".join(lines) + "\n", stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with patch("hub.installer.subprocess.run", side_effect=fake_run):
                cat = inst.catalog_status()
            is_active_calls = [c for c in seen_cmds if c[:2] == ["systemctl", "is-active"]]
            self.assertEqual(len(is_active_calls), 1)
            self.assertEqual(set(is_active_calls[0][2:]), {"xiaomi-dockerctl.service", "xiaomi-webdav.service"})
            pkg_by_id = {p["id"]: p for p in cat["packages"]}
            self.assertEqual(pkg_by_id["dockerctl"]["serviceStatus"], "active")
            self.assertEqual(pkg_by_id["webdav"]["serviceStatus"], "failed")

            # 2. Timeout falls back cleanly to unknown without raising
            with patch("hub.installer.subprocess.run", side_effect=subprocess.TimeoutExpired(["systemctl"], 3.0)):
                cat_timeout = inst.catalog_status(verified_catalog={"schemaVersion": 1, "packages": []})
            pkg_timeout = {p["id"]: p for p in cat_timeout["packages"]}
            self.assertEqual(pkg_timeout["dockerctl"]["serviceStatus"], "unknown")
            self.assertEqual(pkg_timeout["webdav"]["serviceStatus"], "unknown")

            # 3. control_plugin_service executes start/stop/restart without disable and returns refreshed status
            ctrl_cmds: list[list[str]] = []
            state_map = {"xiaomi-dockerctl.service": "active"}

            def fake_ctrl(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
                ctrl_cmds.append(list(cmd))
                if cmd[:2] == ["systemctl", "stop"]:
                    state_map[cmd[2]] = "inactive"
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                if cmd[:2] in (["systemctl", "start"], ["systemctl", "restart"]):
                    state_map[cmd[2]] = "active"
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                if cmd[:2] == ["systemctl", "is-active"]:
                    val = state_map.get(cmd[2], "unknown")
                    return subprocess.CompletedProcess(cmd, 0 if val == "active" else 3, stdout=f"{val}\n", stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with patch("hub.installer.subprocess.run", side_effect=fake_ctrl):
                stop_res = inst.control_plugin_service("dockerctl", "stop")
                start_res = inst.control_plugin_service("dockerctl", "start")
                restart_res = inst.control_plugin_service("dockerctl", "restart")
            self.assertEqual(stop_res["serviceStatus"], "inactive")
            self.assertEqual(start_res["serviceStatus"], "active")
            self.assertEqual(restart_res["serviceStatus"], "active")
            self.assertIn(["systemctl", "stop", "xiaomi-dockerctl.service"], ctrl_cmds)
            self.assertIn(["systemctl", "start", "xiaomi-dockerctl.service"], ctrl_cmds)
            self.assertIn(["systemctl", "restart", "xiaomi-dockerctl.service"], ctrl_cmds)
            self.assertFalse(any("disable" in c for c in ctrl_cmds))

            # 4. Command failure is sanitized (no raw stderr or system paths leaked)
            with patch(
                "hub.installer.subprocess.run",
                return_value=subprocess.CompletedProcess(
                    ["systemctl", "restart", "xiaomi-dockerctl.service"],
                    1,
                    stdout="",
                    stderr="Failed to restart /etc/systemd/system/xiaomi-dockerctl.service: Unit masked",
                ),
            ):
                with self.assertRaises(HubError) as err_ctx:
                    inst.control_plugin_service("dockerctl", "restart")
            self.assertEqual(err_ctx.exception.code, "PLUGIN_SERVICE_CONTROL_FAILED")
            self.assertNotIn("/etc/systemd/system", str(err_ctx.exception))
            self.assertNotIn("Unit masked", str(err_ctx.exception))

            # 5. Unmanaged / unknown plugins are rejected
            with self.assertRaises(HubError) as unmanaged_ctx:
                inst.control_plugin_service("motrix", "start")
            self.assertEqual(unmanaged_ctx.exception.code, "PLUGIN_NOT_MANAGED")



if __name__ == "__main__":
    unittest.main()

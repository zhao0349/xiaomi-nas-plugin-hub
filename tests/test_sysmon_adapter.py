"""Offline verification for M1b sysmon package builder, legacy restore handover, and boot recovery."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import hub.installer as installer_mod
from hub.installer import HubError, HubInstaller
from scripts.build_catalog import build_catalog


def _create_fake_minas_checkout(base: Path) -> Path:
    minas = base / "minas-fixture"
    sysmon = minas / "xiaomi-nas-plugin-sysmon"
    (sysmon / "files").mkdir(parents=True, exist_ok=True)
    (sysmon / "ui").mkdir(parents=True, exist_ok=True)
    (sysmon / "files" / "httpd.py").write_text("#!/usr/bin/env python3\n# sysmon httpd\n", encoding="utf-8")
    (sysmon / "files" / "server.sh").write_text("#!/bin/sh\necho running\n", encoding="utf-8")
    (sysmon / "ui" / "index.html").write_text("<html><body>sysmon</body></html>\n", encoding="utf-8")
    (sysmon / "ui" / "app.js").write_text("console.log('sysmon');\n", encoding="utf-8")
    (sysmon / "ui" / "style.css").write_text("body { margin: 0; }\n", encoding="utf-8")
    (sysmon / "ui" / "sysmon.cgi").write_text("#!/bin/sh\necho cgi\n", encoding="utf-8")
    (sysmon / "ui" / "icon.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    return minas


class SysmonAdapterTest(unittest.TestCase):
    def test_build_catalog_rejects_unverified_checkout_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            minas = _create_fake_minas_checkout(work)
            with self.assertRaises(RuntimeError):
                build_catalog(
                    minas_dir=minas,
                    output_dir=work / "catalog",
                    signing_key=work / "keys" / "signing.pem",
                    create_key=True,
                    allow_unverified_source=False,
                )

    def test_failed_install_restores_legacy_handover_and_halts_on_disable_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            minas = _create_fake_minas_checkout(work)
            catalog_dir = work / "catalog"
            key_file = work / "keys" / "signing.pem"
            build_catalog(
                minas_dir=minas,
                output_dir=catalog_dir,
                signing_key=key_file,
                create_key=True,
                allow_unverified_source=True,
            )

            nas_root = work / "nas-root"
            legacy_restore_unit = nas_root / "etc/systemd/system/sysmon-restore.service"
            legacy_service_unit = nas_root / "etc/systemd/system/sysmon.service"
            legacy_restore_sh = nas_root / "data/backup/plugins/sysmon/restore.sh"
            legacy_restore_unit.parent.mkdir(parents=True, exist_ok=True)
            legacy_restore_sh.parent.mkdir(parents=True, exist_ok=True)
            legacy_restore_unit.write_text("[Unit]\nDescription=legacy restore\n", encoding="utf-8")
            legacy_service_unit.write_text("[Unit]\nDescription=legacy sysmon\n", encoding="utf-8")
            legacy_restore_sh.write_text("#!/bin/sh\necho legacy restore\n", encoding="utf-8")

            pub_key = catalog_dir / "repository-public.pem"
            installer = HubInstaller(
                catalog_dir=catalog_dir,
                public_key=pub_key,
                user_id="u10001",
                root=nas_root,
                execute_system=False,
            )

            # Case 1: systemctl disable --now failure aborts takeover before moving files
            def fail_on_disable(cmd: list[str]) -> None:
                if cmd[:3] == ["systemctl", "disable", "--now"]:
                    raise HubError("systemctl disable failed")

            with patch.object(installer, "_run_cmd", side_effect=fail_on_disable):
                with self.assertRaises(HubError):
                    installer.install("sysmon")

            self.assertTrue(legacy_restore_unit.is_file())
            self.assertTrue(legacy_service_unit.is_file())
            self.assertTrue(legacy_restore_sh.is_file())

            # Case 2: archive copy fails AFTER systemctl disable --now succeeded -> restores unit state
            restored_units: list[tuple[str, bool, bool]] = []
            orig_replace = installer_mod._replace_tree_or_file

            def fail_archive_copy(src: Path, dst: Path) -> None:
                if dst.name == "sysmon-restore.service.legacy":
                    raise OSError("disk full archiving legacy unit")
                orig_replace(src, dst)

            with (
                patch.object(installer, "_unit_query", return_value=True),
                patch.object(
                    installer,
                    "_restore_legacy_unit_state",
                    side_effect=lambda u, en, ac: restored_units.append((u, en, ac)),
                ),
                patch("hub.installer._replace_tree_or_file", side_effect=fail_archive_copy),
            ):
                with self.assertRaises(HubError):
                    installer.install("sysmon")

            self.assertEqual(restored_units, [("sysmon-restore.service", True, True)])
            self.assertTrue(legacy_restore_unit.is_file())
            self.assertTrue(legacy_service_unit.is_file())
            self.assertTrue(legacy_restore_sh.is_file())

            # Case 3: nginx -t fails after legacy files were moved -> rollback restores all legacy files & unit state
            restored_units.clear()

            def fail_on_nginx(cmd: list[str]) -> None:
                if cmd == ["nginx", "-t"]:
                    raise HubError("nginx config test failed")

            with (
                patch.object(installer, "_unit_query", return_value=True),
                patch.object(
                    installer,
                    "_restore_legacy_unit_state",
                    side_effect=lambda u, en, ac: restored_units.append((u, en, ac)),
                ),
                patch.object(installer, "_run_cmd", side_effect=fail_on_nginx),
            ):
                with self.assertRaises(HubError):
                    installer.install("sysmon")

            self.assertEqual(
                restored_units,
                [("sysmon.service", True, True), ("sysmon-restore.service", True, True)],
            )
            self.assertTrue(legacy_restore_unit.is_file())
            self.assertTrue(legacy_service_unit.is_file())
            self.assertTrue(legacy_restore_sh.is_file())
            self.assertFalse((nas_root / "etc/systemd/system/xiaomi-sysmon.service").exists())
            self.assertFalse(
                (nas_root / "etc/systemd/system/xiaomi-plugin-hub-restore.service").exists()
            )
            self.assertFalse((nas_root / "data/plugin/plugin-hub/current").exists())

    def test_sysmon_legacy_restore_handover_boot_recovery_and_no_resurrection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            minas = _create_fake_minas_checkout(work)
            catalog_dir = work / "catalog"
            key_file = work / "keys" / "signing.pem"
            build_info = build_catalog(
                minas_dir=minas,
                output_dir=catalog_dir,
                signing_key=key_file,
                create_key=True,
                allow_unverified_source=True,
            )
            self.assertEqual(build_info["catalog"]["packages"][0]["id"], "sysmon")
            self.assertEqual(build_info["catalog"]["packages"][0]["version"], "1.0.1-hub.1")

            nas_root = work / "nas-root"
            reg_path = nas_root / "data/plugin/u10001.list"
            reg_path.parent.mkdir(parents=True, exist_ok=True)
            reg_path.write_text(
                json.dumps(
                    {
                        "baidupan": {"status": "running", "info": {"plugin": "baidupan", "id": 1, "port": "9000"}},
                        "xunlei": {"status": "running", "info": {"plugin": "xunlei", "id": 2, "port": "9200"}},
                        "communitystore": {
                            "status": "running",
                            "info": {"plugin": "communitystore", "id": 11002, "port": "18119"},
                        },
                    }
                ),
                encoding="utf-8",
            )

            legacy_restore_unit = nas_root / "etc/systemd/system/sysmon-restore.service"
            legacy_service_unit = nas_root / "etc/systemd/system/sysmon.service"
            legacy_restore_sh = nas_root / "data/backup/plugins/sysmon/restore.sh"
            legacy_restore_unit.parent.mkdir(parents=True, exist_ok=True)
            legacy_restore_sh.parent.mkdir(parents=True, exist_ok=True)
            legacy_restore_unit.write_text("[Unit]\nDescription=legacy restore\n", encoding="utf-8")
            legacy_service_unit.write_text("[Unit]\nDescription=legacy sysmon\n", encoding="utf-8")
            legacy_restore_sh.write_text("#!/bin/sh\necho legacy restore\n", encoding="utf-8")

            pub_key = catalog_dir / "repository-public.pem"
            installer = HubInstaller(
                catalog_dir=catalog_dir,
                public_key=pub_key,
                user_id="u10001",
                root=nas_root,
                execute_system=False,
            )

            recorded_cmds: list[list[str]] = []
            orig_run_cmd = installer._run_cmd

            def spy_run_cmd(cmd: list[str]) -> None:
                recorded_cmds.append(cmd)
                orig_run_cmd(cmd)

            with patch.object(installer, "_run_cmd", side_effect=spy_run_cmd):
                result = installer.install("sysmon")

            self.assertTrue(result["ok"])
            self.assertTrue(result["legacyMigration"]["disarmed"])
            self.assertFalse(legacy_restore_unit.exists())
            self.assertFalse(legacy_restore_sh.exists())
            self.assertFalse(legacy_service_unit.exists())
            self.assertTrue(
                (nas_root / "data/plugin/plugin-hub/migrations/sysmon/restore.sh.legacy").is_file()
            )
            self.assertIn(
                ["systemctl", "enable", "xiaomi-plugin-hub-restore.service"],
                recorded_cmds,
            )

            # Verify unified boot restore unit and deployed hub runtime exist
            hub_restore_unit = nas_root / "etc/systemd/system/xiaomi-plugin-hub-restore.service"
            self.assertTrue(hub_restore_unit.is_file())
            self.assertIn(
                "--user-id u10001 restore",
                hub_restore_unit.read_text(encoding="utf-8"),
            )
            deployed_hub_cwd = nas_root / "data/plugin/plugin-hub/current"
            self.assertTrue((deployed_hub_cwd / "hub" / "cli.py").is_file())

            # Execute install/upgrade directly from deployed /data/plugin/plugin-hub/current (no SameFileError)
            reinstall_proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "hub.cli",
                    "--catalog-dir",
                    str(catalog_dir),
                    "--public-key",
                    str(pub_key),
                    "--user-id",
                    "u10001",
                    "--root",
                    str(nas_root),
                    "--no-system",
                    "install",
                    "sysmon",
                ],
                cwd=deployed_hub_cwd,
                capture_output=True,
                text=True,
                check=True,
            )
            reinstall_res = json.loads(reinstall_proc.stdout.strip())
            self.assertTrue(reinstall_res["ok"])
            self.assertEqual(reinstall_res["version"], "1.0.1-hub.1")

            nginx_conf = (nas_root / "etc/nginx/conf.d/luci/xiaomi-sysmon.conf").read_text(encoding="utf-8")
            self.assertIn("^/plugin/u?10001/sysmon/api/", nginx_conf)
            self.assertTrue((nas_root / "data/plugin/sysmon/current/httpd.py").is_file())
            self.assertTrue((nas_root / "home/u10001/plugin/sysmon/src/ui/sysmon.cgi").is_file())

            # Simulate NAS reboot: wipe /home/u10001/plugin, /data/plugin/www/u10001, and reset .list to official only
            shutil.rmtree(nas_root / "home/u10001/plugin")
            shutil.rmtree(nas_root / "data/plugin/www/u10001")
            reg_path.write_text(
                json.dumps(
                    {
                        "baidupan": {"status": "running", "info": {"plugin": "baidupan", "id": 1, "port": "9000"}},
                        "xunlei": {"status": "running", "info": {"plugin": "xunlei", "id": 2, "port": "9200"}},
                    }
                ),
                encoding="utf-8",
            )

            # Execute restore via the deployed /data/plugin/plugin-hub/current/hub/cli.py entrypoint
            cli_proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "hub.cli",
                    "--catalog-dir",
                    str(catalog_dir),
                    "--public-key",
                    str(pub_key),
                    "--user-id",
                    "u10001",
                    "--root",
                    str(nas_root),
                    "--no-system",
                    "restore",
                ],
                cwd=deployed_hub_cwd,
                capture_output=True,
                text=True,
                check=True,
            )
            restore_res = json.loads(cli_proc.stdout.strip())
            self.assertEqual(restore_res["restored"], ["sysmon"])
            self.assertTrue((nas_root / "home/u10001/plugin/sysmon/src/ui/index.html").is_file())
            self.assertTrue((nas_root / "data/plugin/www/u10001/sysmon/index.html").is_file())
            restored_reg = json.loads(reg_path.read_text(encoding="utf-8"))
            self.assertIn("baidupan", restored_reg)
            self.assertIn("xunlei", restored_reg)
            self.assertIn("sysmon", restored_reg)
            self.assertEqual(restored_reg["sysmon"]["info"]["version"], "1.0.1-hub.1")

            # Uninstall sysmon, then simulate another reboot and verify sysmon does NOT resurrect
            installer.uninstall("sysmon")
            reg_after_uninstall = json.loads(reg_path.read_text(encoding="utf-8"))
            self.assertNotIn("sysmon", reg_after_uninstall)
            self.assertIn("baidupan", reg_after_uninstall)

            restore_after_uninstall = installer.restore_managed()
            self.assertEqual(restore_after_uninstall["restored"], [])
            reg_after_reboot = json.loads(reg_path.read_text(encoding="utf-8"))
            self.assertNotIn("sysmon", reg_after_reboot)
            self.assertFalse((nas_root / "home/u10001/plugin/sysmon/src/ui").exists())


if __name__ == "__main__":
    unittest.main()

"""Offline verification for M1b sysmon package builder, legacy restore handover, and boot recovery."""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from hub.installer import HubInstaller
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
            # Seed official apps and communitystore in .list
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

            # Seed legacy deploy2.sh artifacts (sysmon-restore.service + restore.sh + sysmon.service)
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

            result = installer.install("sysmon")
            self.assertTrue(result["ok"])
            self.assertTrue(result["legacyMigration"]["disarmed"])
            self.assertFalse(legacy_restore_unit.exists())
            self.assertFalse(legacy_restore_sh.exists())
            self.assertFalse(legacy_service_unit.exists())
            self.assertTrue(
                (nas_root / "data/plugin/plugin-hub/migrations/sysmon/restore.sh.legacy").is_file()
            )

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

            restore_res = installer.restore_managed()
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

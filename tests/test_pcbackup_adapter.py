"""Offline verification for M2b pcbackup package builder, one-time state migration, and boot recovery."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

import hub.installer as installer_mod
from hub.installer import HubError, HubInstaller
from scripts.build_catalog import build_catalog


def _create_fake_minas_checkout(base: Path) -> Path:
    minas = base / "minas-fixture"

    sysmon = minas / "xiaomi-nas-plugin-sysmon"
    (sysmon / "files").mkdir(parents=True, exist_ok=True)
    (sysmon / "ui").mkdir(parents=True, exist_ok=True)
    (sysmon / "files" / "httpd.py").write_text("#!/usr/bin/env python3\n# sysmon\n", encoding="utf-8")
    (sysmon / "files" / "server.sh").write_text("#!/bin/sh\necho sysmon\n", encoding="utf-8")
    (sysmon / "ui" / "index.html").write_text("<html>sysmon</html>\n", encoding="utf-8")
    (sysmon / "ui" / "app.js").write_text("console.log('sysmon');\n", encoding="utf-8")
    (sysmon / "ui" / "style.css").write_text("body{}\n", encoding="utf-8")
    (sysmon / "ui" / "sysmon.cgi").write_text("#!/bin/sh\necho cgi\n", encoding="utf-8")
    (sysmon / "ui" / "icon.png").write_bytes(b"\x89PNG\r\n\x1a\n")

    dockerctl = minas / "xiaomi-nas-plugin-dockerctl"
    (dockerctl / "src" / "files").mkdir(parents=True, exist_ok=True)
    (dockerctl / "src" / "ui").mkdir(parents=True, exist_ok=True)
    (dockerctl / "scripts").mkdir(parents=True, exist_ok=True)
    (dockerctl / "src" / "files" / "httpd.py").write_text("#!/usr/bin/env python3\n# dockerctl\n", encoding="utf-8")
    (dockerctl / "src" / "files" / "server.sh").write_text("#!/bin/sh\necho dockerctl\n", encoding="utf-8")
    (dockerctl / "scripts" / "skopeo-container").write_text("#!/bin/sh\necho skopeo\n", encoding="utf-8")
    (dockerctl / "src" / "ui" / "index.html").write_text("<html>dockerctl</html>\n", encoding="utf-8")
    (dockerctl / "src" / "ui" / "app.js").write_text("console.log('dockerctl');\n", encoding="utf-8")
    (dockerctl / "src" / "ui" / "style.css").write_text("body{}\n", encoding="utf-8")
    (dockerctl / "src" / "ui" / "config").write_text("{}\n", encoding="utf-8")
    (dockerctl / "src" / "ui" / "dockerctl.cgi").write_text("#!/bin/sh\necho cgi\n", encoding="utf-8")
    (dockerctl / "src" / "ui" / "icon.png").write_bytes(b"\x89PNG\r\n\x1a\n")

    pcbackup = minas / "xiaomi-nas-plugin-pcbackup"
    (pcbackup / "src" / "files").mkdir(parents=True, exist_ok=True)
    (pcbackup / "src" / "ui").mkdir(parents=True, exist_ok=True)
    (pcbackup / "src" / "files" / "httpd.py").write_text("#!/usr/bin/env python3\n# pcbackup\n", encoding="utf-8")
    (pcbackup / "src" / "files" / "server.sh").write_text("#!/bin/sh\necho pcbackup\n", encoding="utf-8")
    (pcbackup / "src" / "ui" / "index.html").write_text("<html>pcbackup</html>\n", encoding="utf-8")
    (pcbackup / "src" / "ui" / "app.js").write_text("console.log('pcbackup');\n", encoding="utf-8")
    (pcbackup / "src" / "ui" / "style.css").write_text("body{}\n", encoding="utf-8")
    (pcbackup / "src" / "ui" / "config").write_text('{"name":"pcbackup"}\n', encoding="utf-8")
    (pcbackup / "src" / "ui" / "pcbackup.cgi").write_text("#!/bin/sh\necho cgi\n", encoding="utf-8")
    (pcbackup / "src" / "ui" / "icon.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    return minas


class PcbackupAdapterTest(unittest.TestCase):
    def test_pcbackup_migrates_legacy_etc_once_and_preserves_state_across_upgrades_and_uninstall(self) -> None:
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
            pkg_ids = [pkg["id"] for pkg in build_info["catalog"]["packages"]]
            self.assertIn("sysmon", pkg_ids)
            self.assertIn("dockerctl", pkg_ids)
            self.assertIn("pcbackup", pkg_ids)

            nas_root = work / "nas-root"
            reg_path = nas_root / "data/plugin/u10001.list"
            reg_path.parent.mkdir(parents=True, exist_ok=True)
            reg_path.write_text(
                json.dumps(
                    {
                        "baidupan": {"status": "running", "info": {"plugin": "baidupan", "id": 1, "port": "9000"}},
                        "xunlei": {"status": "running", "info": {"plugin": "xunlei", "id": 2, "port": "9200"}},
                    }
                ),
                encoding="utf-8",
            )

            # Seed legacy pcbackup service, restore unit, and /home/u10001/plugin/pcbackup/etc state
            legacy_restore_unit = nas_root / "etc/systemd/system/pcbackup-restore.service"
            legacy_service_unit = nas_root / "etc/systemd/system/pcbackup.service"
            legacy_restore_sh = nas_root / "data/backup/plugins/pcbackup/restore.sh"
            legacy_restore_unit.parent.mkdir(parents=True, exist_ok=True)
            legacy_restore_sh.parent.mkdir(parents=True, exist_ok=True)
            legacy_restore_unit.write_text("[Unit]\nDescription=legacy pcbackup restore\n", encoding="utf-8")
            legacy_service_unit.write_text("[Unit]\nDescription=legacy pcbackup\n", encoding="utf-8")
            legacy_restore_sh.write_text("#!/bin/sh\necho legacy restore\n", encoding="utf-8")

            legacy_etc = nas_root / "home/u10001/plugin/pcbackup/etc"
            (legacy_etc / "jobs" / "job-1").mkdir(parents=True, exist_ok=True)
            (legacy_etc / "jobs.json").write_text('[{"id":"job-1","name":"Docs"}]\n', encoding="utf-8")
            (legacy_etc / "history.json").write_text('[{"id":"run-1","status":"done"}]\n', encoding="utf-8")
            (legacy_etc / "jobs" / "job-1" / "pending-run.json").write_text('{"run_id":"r1","uploaded":12}\n', encoding="utf-8")

            pub_key = catalog_dir / "repository-public.pem"
            installer = HubInstaller(
                catalog_dir=catalog_dir,
                public_key=pub_key,
                user_id="u10001",
                root=nas_root,
                execute_system=False,
            )

            installer.install("sysmon")
            installer.install("dockerctl")
            res = installer.install("pcbackup")
            self.assertTrue(res["ok"])
            self.assertEqual(res["version"], "1.6.4-hub.1")
            self.assertTrue(res["legacyMigration"]["disarmed"])
            self.assertIn("migratedState", res["legacyMigration"])

            state_dir = nas_root / "data/backup/plugins/pcbackup/state"
            self.assertEqual(
                json.loads((state_dir / "jobs.json").read_text(encoding="utf-8")),
                [{"id": "job-1", "name": "Docs"}],
            )
            self.assertEqual(
                json.loads((state_dir / "jobs" / "job-1" / "pending-run.json").read_text(encoding="utf-8")),
                {"run_id": "r1", "uploaded": 12},
            )
            # Legacy etc is retained as backup
            self.assertTrue((legacy_etc / "jobs.json").is_file())

            # Verify systemd and nginx configuration
            systemd_unit = (nas_root / "etc/systemd/system/xiaomi-pcbackup.service").read_text(encoding="utf-8")
            self.assertIn("Environment=PCBACKUP_DATA=/data/backup/plugins/pcbackup/state", systemd_unit)
            self.assertIn("Environment=PLUG_USER=u10001", systemd_unit)
            nginx_conf = (nas_root / "etc/nginx/conf.d/luci/xiaomi-pcbackup.conf").read_text(encoding="utf-8")
            self.assertIn("^/plugin/u?10001/pcbackup/api/", nginx_conf)
            self.assertIn("client_max_body_size 256m;", nginx_conf)
            self.assertIn("proxy_request_buffering off;", nginx_conf)

            # Mutate /data/backup/plugins/pcbackup/state to simulate newer backup progress, then reinstall/upgrade
            (state_dir / "jobs.json").write_text(
                '[{"id":"job-1","name":"Docs"},{"id":"job-2","name":"Photos"}]\n',
                encoding="utf-8",
            )
            installer.install("pcbackup")
            self.assertEqual(
                len(json.loads((state_dir / "jobs.json").read_text(encoding="utf-8"))),
                2,
                "Existing /data/backup/plugins/pcbackup/state must never be overwritten by legacy etc on upgrade",
            )

            # Simulate NAS reboot and run deployed restore CLI
            shutil.rmtree(nas_root / "home/u10001/plugin")
            shutil.rmtree(nas_root / "data/plugin/www/u10001")
            reg_path.write_text(
                json.dumps({"baidupan": {"status": "running", "info": {"plugin": "baidupan", "id": 1, "port": "9000"}}}),
                encoding="utf-8",
            )

            deployed_hub_cwd = nas_root / "data/plugin/plugin-hub/current"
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
            self.assertEqual(restore_res["restored"], ["dockerctl", "pcbackup", "sysmon"])

            # Uninstall pcbackup: program & registry entry removed, /data/backup/plugins/pcbackup/state preserved
            installer.uninstall("pcbackup")
            reg_after_uninstall = json.loads(reg_path.read_text(encoding="utf-8"))
            self.assertNotIn("pcbackup", reg_after_uninstall)
            self.assertIn("sysmon", reg_after_uninstall)
            self.assertIn("dockerctl", reg_after_uninstall)
            self.assertEqual(len(json.loads((state_dir / "jobs.json").read_text(encoding="utf-8"))), 2)

    def test_failed_first_pcbackup_install_rolls_back_migrated_state_and_legacy_service(self) -> None:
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
                plugin_ids=["pcbackup"],
            )

            nas_root = work / "nas-root"
            legacy_service_unit = nas_root / "etc/systemd/system/pcbackup.service"
            legacy_service_unit.parent.mkdir(parents=True, exist_ok=True)
            legacy_service_unit.write_text("[Unit]\nDescription=legacy pcbackup\n", encoding="utf-8")

            legacy_etc = nas_root / "home/u10001/plugin/pcbackup/etc"
            legacy_etc.mkdir(parents=True, exist_ok=True)
            (legacy_etc / "jobs.json").write_text('[{"id":"job-1"}]\n', encoding="utf-8")

            installer = HubInstaller(
                catalog_dir=catalog_dir,
                public_key=catalog_dir / "repository-public.pem",
                user_id="u10001",
                root=nas_root,
                execute_system=False,
            )

            def fail_on_nginx(cmd: list[str]) -> None:
                if cmd == ["nginx", "-t"]:
                    raise HubError("nginx config test failed")

            with patch.object(installer, "_run_cmd", side_effect=fail_on_nginx):
                with self.assertRaises(HubError):
                    installer.install("pcbackup")

            self.assertTrue(legacy_service_unit.is_file())
            self.assertTrue((legacy_etc / "jobs.json").is_file())
            self.assertFalse((nas_root / "data/backup/plugins/pcbackup/state").exists())

    def test_post_start_failure_stops_new_service_first_and_preserves_migrated_pcbackup_state(self) -> None:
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
                plugin_ids=["pcbackup"],
            )

            nas_root = work / "nas-root"
            legacy_etc = nas_root / "home/u10001/plugin/pcbackup/etc"
            (legacy_etc / "jobs" / "job-1").mkdir(parents=True, exist_ok=True)
            (legacy_etc / "jobs.json").write_text('[{"id":"job-1"}]\n', encoding="utf-8")

            installer = HubInstaller(
                catalog_dir=catalog_dir,
                public_key=catalog_dir / "repository-public.pem",
                user_id="u10001",
                root=nas_root,
                execute_system=False,
            )

            events: list[str] = []
            state_dir = nas_root / "data/backup/plugins/pcbackup/state"
            checkpoint_file = state_dir / "jobs" / "job-1" / "pending-run.json"
            service_unit_path = nas_root / "etc/systemd/system/xiaomi-pcbackup.service"
            orig_remove_path = installer_mod._remove_path

            def spy_run_cmd(cmd: list[str]) -> None:
                if cmd == ["systemctl", "restart", "xiaomi-pcbackup.service"]:
                    events.append("start_new_service")
                    # Simulate new pcbackup backend writing a resume checkpoint after starting
                    checkpoint_file.write_text('{"run_id":"r-new","uploaded":99}\n', encoding="utf-8")
                elif cmd == ["systemctl", "stop", "xiaomi-pcbackup.service"]:
                    self.assertTrue(service_unit_path.exists())
                    self.assertTrue(checkpoint_file.is_file())
                    events.append("stop:xiaomi-pcbackup.service")

            def spy_remove_path(target: Path) -> None:
                if target == service_unit_path:
                    events.append("remove_service_unit")
                orig_remove_path(target)

            state_target = installer.state_dir / "pcbackup.json"
            orig_atomic_write = installer_mod.atomic_write_json

            def fail_on_state_write(path: Path, payload: Any, mode: int = 0o644) -> None:
                if path == state_target:
                    events.append("state_write_failed")
                    raise OSError("disk full writing final state file")
                orig_atomic_write(path, payload, mode=mode)

            with (
                patch.object(installer, "_run_cmd", side_effect=spy_run_cmd),
                patch.object(installer, "_unit_query", return_value=False),
                patch("hub.installer._remove_path", side_effect=spy_remove_path),
                patch("hub.installer.atomic_write_json", side_effect=fail_on_state_write),
            ):
                with self.assertRaises(HubError):
                    installer.install("pcbackup")

            self.assertEqual(
                events[:4],
                [
                    "start_new_service",
                    "state_write_failed",
                    "stop:xiaomi-pcbackup.service",
                    "remove_service_unit",
                ],
            )
            # Latest migrated state and post-start checkpoint MUST be preserved
            self.assertTrue((state_dir / "jobs.json").is_file())
            self.assertEqual(
                json.loads(checkpoint_file.read_text(encoding="utf-8")),
                {"run_id": "r-new", "uploaded": 99},
            )
            self.assertFalse(service_unit_path.exists())

            # Case 2: If stopping the new service fails (or remains active),
            # destructive program rollback and legacy unit restoration MUST NOT execute.
            legacy_service_unit = nas_root / "etc/systemd/system/pcbackup.service"
            legacy_service_unit.parent.mkdir(parents=True, exist_ok=True)
            legacy_service_unit.write_text("[Unit]\nDescription=legacy pcbackup\n", encoding="utf-8")
            restored_legacy_units: list[str] = []

            def fail_on_stop_cmd(cmd: list[str]) -> None:
                if cmd == ["systemctl", "stop", "xiaomi-pcbackup.service"]:
                    raise HubError("systemctl failed: stop timed out")

            with (
                patch.object(installer, "_run_cmd", side_effect=fail_on_stop_cmd),
                patch.object(
                    installer,
                    "_restore_legacy_unit_state",
                    side_effect=lambda u, en, ac: restored_legacy_units.append(u),
                ),
                patch("hub.installer.atomic_write_json", side_effect=fail_on_state_write),
            ):
                with self.assertRaises(HubError) as ctx:
                    installer.install("pcbackup")

            self.assertIn("rollback was aborted", str(ctx.exception))
            self.assertEqual(restored_legacy_units, [])
            self.assertTrue(service_unit_path.is_file())
            self.assertTrue((nas_root / "data/plugin/pcbackup/current/httpd.py").is_file())
            self.assertFalse(legacy_service_unit.exists())
            self.assertTrue(checkpoint_file.is_file())


if __name__ == "__main__":
    unittest.main()

"""Offline verification for M2a dockerctl package builder, legacy Compose migration, and boot recovery."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from typing import Any
from unittest.mock import patch

import hub.installer as installer_mod
from hub.installer import HubError, HubInstaller
from scripts.build_catalog import build_catalog


def _create_fake_minas_checkout(base: Path) -> Path:
    minas = base / "minas-fixture"
    dockerctl = minas / "xiaomi-nas-plugin-dockerctl"
    (dockerctl / "src" / "files").mkdir(parents=True, exist_ok=True)
    (dockerctl / "src" / "ui").mkdir(parents=True, exist_ok=True)
    (dockerctl / "scripts").mkdir(parents=True, exist_ok=True)
    (dockerctl / "src" / "files" / "httpd.py").write_text("#!/usr/bin/env python3\n# dockerctl httpd\n", encoding="utf-8")
    (dockerctl / "src" / "files" / "server.sh").write_text("#!/bin/sh\necho dockerctl\n", encoding="utf-8")
    (dockerctl / "scripts" / "skopeo-container").write_text(
        "#!/bin/sh\nexec /data/docker/docker run --rm quay.io/skopeo/stable:latest \"$@\"\n",
        encoding="utf-8",
    )
    (dockerctl / "src" / "ui" / "index.html").write_text("<html><body>dockerctl</body></html>\n", encoding="utf-8")
    (dockerctl / "src" / "ui" / "app.js").write_text("console.log('dockerctl');\n", encoding="utf-8")
    (dockerctl / "src" / "ui" / "style.css").write_text("body { margin: 0; }\n", encoding="utf-8")
    (dockerctl / "src" / "ui" / "config").write_text('{"name":"dockerctl"}\n', encoding="utf-8")
    (dockerctl / "src" / "ui" / "dockerctl.cgi").write_text("#!/bin/sh\necho cgi\n", encoding="utf-8")
    (dockerctl / "src" / "ui" / "icon.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    return minas


class DockerctlAdapterTest(unittest.TestCase):
    def test_dockerctl_bundle_preserves_executable_permissions_and_coexists_with_devicemanager(self) -> None:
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
            self.assertIn("devicemanager", pkg_ids)
            self.assertIn("dockerctl", pkg_ids)

            bundle_zip = catalog_dir / "bundles" / "dockerctl-1.0.0-hub.1.bundle.zip"
            self.assertTrue(bundle_zip.is_file())
            with zipfile.ZipFile(bundle_zip, "r") as zf:
                skopeo_info = zf.getinfo("runtime/skopeo-container")
                cgi_info = zf.getinfo("ui/dockerctl.cgi")
                self.assertEqual((skopeo_info.external_attr >> 16) & 0o777, 0o755)
                self.assertEqual((cgi_info.external_attr >> 16) & 0o777, 0o755)

            nas_root = work / "nas-root"
            reg_path = nas_root / "data/plugin/u10001.list"
            reg_path.parent.mkdir(parents=True, exist_ok=True)
            reg_path.write_text(
                json.dumps(
                    {
                        "baidupan": {"status": "running", "info": {"plugin": "baidupan", "id": 1, "port": "9000"}},
                        "communitystore": {
                            "status": "running",
                            "info": {"plugin": "communitystore", "id": 11002, "port": "18119"},
                        },
                    }
                ),
                encoding="utf-8",
            )

            # Seed legacy dockerctl installation and legacy /tmp/dockerctl/compose projects
            legacy_restore_unit = nas_root / "etc/systemd/system/dockerctl-restore.service"
            legacy_service_unit = nas_root / "etc/systemd/system/dockerctl.service"
            legacy_restore_sh = nas_root / "data/backup/plugins/dockerctl/restore.sh"
            legacy_restore_unit.parent.mkdir(parents=True, exist_ok=True)
            legacy_restore_sh.parent.mkdir(parents=True, exist_ok=True)
            legacy_restore_unit.write_text("[Unit]\nDescription=legacy dockerctl restore\n", encoding="utf-8")
            legacy_service_unit.write_text("[Unit]\nDescription=legacy dockerctl\n", encoding="utf-8")
            legacy_restore_sh.write_text("#!/bin/sh\necho legacy restore\n", encoding="utf-8")

            legacy_compose_proj = nas_root / "tmp/dockerctl/compose/jellyfin"
            legacy_compose_proj.mkdir(parents=True, exist_ok=True)
            (legacy_compose_proj / "docker-compose.yml").write_text("services:\n  jellyfin:\n    image: jellyfin/jellyfin\n", encoding="utf-8")

            existing_compose_proj = nas_root / "data/backup/plugins/dockerctl/compose/immich"
            existing_compose_proj.mkdir(parents=True, exist_ok=True)
            (existing_compose_proj / "docker-compose.yml").write_text("services:\n  immich:\n    image: ghcr.io/immich-app/immich-server\n", encoding="utf-8")
            pull_times = nas_root / "data/backup/plugins/dockerctl/pull-times.json"
            pull_times.write_text('{"jellyfin/jellyfin:latest": 1700000000}\n', encoding="utf-8")

            pub_key = catalog_dir / "repository-public.pem"
            installer = HubInstaller(
                catalog_dir=catalog_dir,
                public_key=pub_key,
                user_id="u10001",
                root=nas_root,
                execute_system=False,
            )

            installer.install("devicemanager")
            res = installer.install("dockerctl")
            self.assertTrue(res["ok"])
            self.assertEqual(res["version"], "1.0.0-hub.1")
            self.assertTrue(res["legacyMigration"]["disarmed"])
            self.assertFalse(legacy_restore_unit.exists())
            self.assertFalse(legacy_service_unit.exists())
            self.assertFalse(legacy_restore_sh.exists())

            # Legacy /tmp/dockerctl/compose/jellyfin migrated while existing immich and pull-times.json preserved
            migrated_jellyfin = nas_root / "data/backup/plugins/dockerctl/compose/jellyfin/docker-compose.yml"
            self.assertTrue(migrated_jellyfin.is_file())
            self.assertTrue((existing_compose_proj / "docker-compose.yml").is_file())
            self.assertTrue(pull_times.is_file())

            # Verify nginx config and systemd unit rendering
            nginx_conf = (nas_root / "etc/nginx/conf.d/luci/xiaomi-dockerctl.conf").read_text(encoding="utf-8")
            self.assertIn("^/plugin/u?10001/dockerctl/api/", nginx_conf)
            self.assertIn("http://127.0.0.1:9302", nginx_conf)
            systemd_unit = (nas_root / "etc/systemd/system/xiaomi-dockerctl.service").read_text(encoding="utf-8")
            self.assertIn("Environment=SKOPEO_BIN=/data/plugin/dockerctl/current/skopeo-container", systemd_unit)
            self.assertIn("Environment=COMPOSE_DIR=/data/backup/plugins/dockerctl/compose", systemd_unit)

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
            self.assertEqual(restore_res["restored"], ["devicemanager", "dockerctl"])
            restored_reg = json.loads(reg_path.read_text(encoding="utf-8"))
            self.assertIn("baidupan", restored_reg)
            self.assertIn("devicemanager", restored_reg)
            self.assertIn("dockerctl", restored_reg)
            self.assertEqual(restored_reg["dockerctl"]["info"]["port"], "9302")

            # Uninstall dockerctl: program & registry entry removed, user compose projects & pull-times preserved
            installer.uninstall("dockerctl")
            reg_after_uninstall = json.loads(reg_path.read_text(encoding="utf-8"))
            self.assertNotIn("dockerctl", reg_after_uninstall)
            self.assertIn("devicemanager", reg_after_uninstall)
            self.assertIn("baidupan", reg_after_uninstall)
            self.assertTrue(migrated_jellyfin.is_file())
            self.assertTrue((existing_compose_proj / "docker-compose.yml").is_file())
            self.assertTrue(pull_times.is_file())

    def test_failed_dockerctl_install_rolls_back_migrated_compose_and_legacy_units(self) -> None:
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
                plugin_ids=["dockerctl"],
            )

            nas_root = work / "nas-root"
            legacy_restore_unit = nas_root / "etc/systemd/system/dockerctl-restore.service"
            legacy_restore_unit.parent.mkdir(parents=True, exist_ok=True)
            legacy_restore_unit.write_text("[Unit]\nDescription=legacy restore\n", encoding="utf-8")

            legacy_compose = nas_root / "tmp/dockerctl/compose/portainer"
            legacy_compose.mkdir(parents=True, exist_ok=True)
            (legacy_compose / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")

            existing_compose = nas_root / "data/backup/plugins/dockerctl/compose/keepme"
            existing_compose.mkdir(parents=True, exist_ok=True)
            (existing_compose / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")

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
                    installer.install("dockerctl")

            self.assertTrue(legacy_restore_unit.is_file())
            self.assertFalse((nas_root / "data/backup/plugins/dockerctl/compose/portainer").exists())
            self.assertTrue((existing_compose / "docker-compose.yml").is_file())

    def test_post_start_failure_stops_new_service_first_and_preserves_migrated_compose_writes(self) -> None:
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
                plugin_ids=["dockerctl"],
            )

            nas_root = work / "nas-root"
            legacy_compose = nas_root / "tmp/dockerctl/compose/portainer"
            legacy_compose.mkdir(parents=True, exist_ok=True)
            (legacy_compose / "docker-compose.yml").write_text("services:\n  old: {}\n", encoding="utf-8")

            installer = HubInstaller(
                catalog_dir=catalog_dir,
                public_key=catalog_dir / "repository-public.pem",
                user_id="u10001",
                root=nas_root,
                execute_system=False,
            )

            events: list[str] = []
            migrated_compose_file = nas_root / "data/backup/plugins/dockerctl/compose/portainer/docker-compose.yml"
            live_marker = nas_root / "data/backup/plugins/dockerctl/compose/portainer/live-write.json"
            service_unit_path = nas_root / "etc/systemd/system/xiaomi-dockerctl.service"
            orig_remove_path = installer_mod._remove_path

            def spy_run_cmd(cmd: list[str]) -> None:
                if cmd == ["systemctl", "restart", "xiaomi-dockerctl.service"]:
                    events.append("start_new_service")
                    # Simulate new service writing updated compose state right after start
                    migrated_compose_file.write_text("services:\n  updated: {}\n", encoding="utf-8")
                    live_marker.write_text('{"deployed":true}\n', encoding="utf-8")
                elif cmd == ["systemctl", "stop", "xiaomi-dockerctl.service"]:
                    self.assertTrue(service_unit_path.exists())
                    self.assertTrue(live_marker.is_file())
                    events.append("stop:xiaomi-dockerctl.service")

            def spy_remove_path(target: Path) -> None:
                if target == service_unit_path:
                    events.append("remove_service_unit")
                orig_remove_path(target)

            state_target = installer.state_dir / "dockerctl.json"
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
                    installer.install("dockerctl")

            self.assertEqual(
                events[:4],
                [
                    "start_new_service",
                    "state_write_failed",
                    "stop:xiaomi-dockerctl.service",
                    "remove_service_unit",
                ],
            )
            # Latest migrated data and post-start writes MUST be preserved
            self.assertEqual(migrated_compose_file.read_text(encoding="utf-8"), "services:\n  updated: {}\n")
            self.assertTrue(live_marker.is_file())
            self.assertFalse(service_unit_path.exists())

            # Case 2: If stopping the new service fails (non-zero returncode or still active),
            # destructive program rollback and legacy unit restoration MUST NOT execute.
            legacy_service_unit = nas_root / "etc/systemd/system/dockerctl.service"
            legacy_service_unit.parent.mkdir(parents=True, exist_ok=True)
            legacy_service_unit.write_text("[Unit]\nDescription=legacy dockerctl\n", encoding="utf-8")
            restored_legacy_units: list[str] = []

            def fail_on_stop_cmd(cmd: list[str]) -> None:
                if cmd == ["systemctl", "stop", "xiaomi-dockerctl.service"]:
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
                    installer.install("dockerctl")

            self.assertIn("rollback was aborted", str(ctx.exception))
            self.assertEqual(restored_legacy_units, [])
            self.assertTrue(service_unit_path.is_file())
            self.assertTrue((nas_root / "data/plugin/dockerctl/current/httpd.py").is_file())
            self.assertFalse(legacy_service_unit.exists())
            self.assertTrue(live_marker.is_file())

    def test_legacy_data_migration_blocks_symlinked_roots_projects_and_nested_symlinks(self) -> None:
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
                plugin_ids=["dockerctl"],
            )

            outside_dir = work / "outside-secret-dir"
            outside_dir.mkdir(parents=True)
            outside_file = outside_dir / "secret.txt"
            outside_file.write_text("TOP_SECRET", encoding="utf-8")

            # Case 1: symlinked /tmp/dockerctl/compose root is ignored completely
            nas_sym_root = work / "nas-sym-root"
            (nas_sym_root / "data/plugin").mkdir(parents=True)
            (nas_sym_root / "tmp/dockerctl").mkdir(parents=True)
            try:
                (nas_sym_root / "tmp/dockerctl/compose").symlink_to(outside_dir, target_is_directory=True)
            except OSError:
                self.skipTest("Symlink creation requires elevated privileges on this Windows host")

            inst_sym = HubInstaller(
                catalog_dir, catalog_dir / "repository-public.pem", user_id="u10001", root=nas_sym_root, execute_system=False
            )
            created_sym: list[Path] = []
            self.assertEqual(inst_sym._migrate_legacy_data("dockerctl", created_sym), [])
            self.assertEqual(created_sym, [])
            self.assertFalse((nas_sym_root / "data/backup/plugins/dockerctl/compose").exists())

            # Case 2: real /tmp/dockerctl/compose ignores symlinked project dir and nested symlinks while migrating regular files
            nas_root = work / "nas-real-root"
            (nas_root / "data/plugin").mkdir(parents=True)
            legacy_compose = nas_root / "tmp/dockerctl/compose"
            legacy_compose.mkdir(parents=True)
            (legacy_compose / "evil-proj").symlink_to(outside_dir, target_is_directory=True)

            good_proj = legacy_compose / "good-proj"
            good_proj.mkdir()
            (good_proj / "docker-compose.yml").write_text("services:\n  app: {}\n", encoding="utf-8")
            (good_proj / "nested-sym.txt").symlink_to(outside_file)
            (good_proj / "nested-sym-dir").symlink_to(outside_dir, target_is_directory=True)

            inst_real = HubInstaller(
                catalog_dir, catalog_dir / "repository-public.pem", user_id="u10001", root=nas_root, execute_system=False
            )
            created_real: list[Path] = []
            migrated = inst_real._migrate_legacy_data("dockerctl", created_real)
            self.assertEqual(migrated, ["good-proj"])
            dst_good = nas_root / "data/backup/plugins/dockerctl/compose/good-proj"
            self.assertTrue((dst_good / "docker-compose.yml").is_file())
            self.assertFalse((dst_good / "nested-sym.txt").exists())
            self.assertFalse((dst_good / "nested-sym.txt").is_symlink())
            self.assertFalse((dst_good / "nested-sym-dir").exists())
            self.assertFalse((dst_good / "nested-sym-dir").is_symlink())
            self.assertFalse((nas_root / "data/backup/plugins/dockerctl/compose/evil-proj").exists())


if __name__ == "__main__":
    unittest.main()

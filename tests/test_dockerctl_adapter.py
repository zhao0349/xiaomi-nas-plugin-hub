"""Offline verification for first-party dockerctl package builder, lifecycle rollback, and boot recovery."""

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
    def test_dockerctl_bundle_includes_first_party_runtime_and_coexists_with_devicemanager(self) -> None:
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

            bundle_zip = catalog_dir / "bundles" / "dockerctl-1.0.0-hub.2.bundle.zip"
            self.assertTrue(bundle_zip.is_file())
            with zipfile.ZipFile(bundle_zip, "r") as zf:
                self.assertIn("runtime/_vendor/hub/services/dockerctl_service.py", zf.namelist())
                self.assertEqual(zf.read("ui/index.html"), zf.read("runtime/ui/index.html"))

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

            existing_compose_proj = nas_root / "data/backup/plugins/dockerctl/compose/immich"
            existing_compose_proj.mkdir(parents=True, exist_ok=True)
            (existing_compose_proj / "docker-compose.yml").write_text(
                "services:\n  immich:\n    image: ghcr.io/immich-app/immich-server\n", encoding="utf-8"
            )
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
            self.assertEqual(res["version"], "1.0.0-hub.2")
            self.assertTrue((existing_compose_proj / "docker-compose.yml").is_file())
            self.assertTrue(pull_times.is_file())

            # Verify nginx config and systemd unit rendering
            nginx_conf = (nas_root / "etc/nginx/conf.d/luci/xiaomi-dockerctl.conf").read_text(encoding="utf-8")
            self.assertIn("^/plugin/u?10001/dockerctl(?:/|$)", nginx_conf)
            self.assertIn("http://unix:/run/xiaomi-dockerctl/http.sock", nginx_conf)
            systemd_unit = (nas_root / "etc/systemd/system/xiaomi-dockerctl.service").read_text(encoding="utf-8")
            self.assertIn("/data/plugin/dockerctl/current/server.py", systemd_unit)
            self.assertIn("--host 127.0.0.1 --port 9302", systemd_unit)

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

            # Default uninstall dockerctl: program & registry entry removed, compose projects & pull-times preserved
            installer.uninstall("dockerctl")
            reg_after_uninstall = json.loads(reg_path.read_text(encoding="utf-8"))
            self.assertNotIn("dockerctl", reg_after_uninstall)
            self.assertIn("devicemanager", reg_after_uninstall)
            self.assertIn("baidupan", reg_after_uninstall)
            self.assertTrue((existing_compose_proj / "docker-compose.yml").is_file())
            self.assertTrue(pull_times.is_file())

    def test_failed_dockerctl_install_rolls_back_and_aborts_on_stop_failure(self) -> None:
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
            compose_dir = nas_root / "data/backup/plugins/dockerctl/compose/portainer"
            compose_dir.mkdir(parents=True, exist_ok=True)
            compose_file = compose_dir / "docker-compose.yml"
            compose_file.write_text("services:\n  old: {}\n", encoding="utf-8")

            installer = HubInstaller(
                catalog_dir=catalog_dir,
                public_key=catalog_dir / "repository-public.pem",
                user_id="u10001",
                root=nas_root,
                execute_system=False,
            )

            # Case 1: Pre-start failure (nginx -t) rolls back unit without disturbing compose definitions
            def fail_on_nginx(cmd: list[str]) -> None:
                if cmd == ["nginx", "-t"]:
                    raise HubError("nginx config test failed")

            with patch.object(installer, "_run_cmd", side_effect=fail_on_nginx):
                with self.assertRaises(HubError):
                    installer.install("dockerctl")

            self.assertFalse((nas_root / "etc/systemd/system/xiaomi-dockerctl.service").exists())
            self.assertTrue(compose_file.is_file())

            # Case 2: Post-start failure stops new service BEFORE touching program files, and preserves compose writes
            events: list[str] = []
            live_marker = compose_dir / "live-write.json"
            service_unit_path = nas_root / "etc/systemd/system/xiaomi-dockerctl.service"
            orig_remove_path = installer_mod._remove_path

            def spy_run_cmd(cmd: list[str]) -> None:
                if cmd == ["systemctl", "restart", "xiaomi-dockerctl.service"]:
                    events.append("start_new_service")
                    compose_file.write_text("services:\n  updated: {}\n", encoding="utf-8")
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
            self.assertEqual(compose_file.read_text(encoding="utf-8"), "services:\n  updated: {}\n")
            self.assertTrue(live_marker.is_file())
            self.assertFalse(service_unit_path.exists())

            # Case 3: If stopping the new service fails, rollback aborts cleanly without leaving concurrent writers
            def fail_on_stop_cmd(cmd: list[str]) -> None:
                if cmd == ["systemctl", "stop", "xiaomi-dockerctl.service"]:
                    raise HubError("systemctl failed: stop timed out")

            with (
                patch.object(installer, "_run_cmd", side_effect=fail_on_stop_cmd),
                patch("hub.installer.atomic_write_json", side_effect=fail_on_state_write),
            ):
                with self.assertRaises(HubError) as ctx:
                    installer.install("dockerctl")

            self.assertIn("rollback was aborted", str(ctx.exception))
            self.assertTrue(service_unit_path.is_file())
            self.assertTrue((nas_root / "data/plugin/dockerctl/current/server.py").is_file())
            self.assertTrue(live_marker.is_file())


if __name__ == "__main__":
    unittest.main()

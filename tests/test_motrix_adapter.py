"""Offline verification for first-party motrix package builder, lifecycle rollback, and boot recovery."""

from __future__ import annotations

import json
import os
import shutil
import stat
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

    motrix = minas / "xiaomi-nas-plugin-motrix"
    (motrix / "src" / "files").mkdir(parents=True, exist_ok=True)
    (motrix / "src" / "ui" / "assets").mkdir(parents=True, exist_ok=True)
    (motrix / "deploy").mkdir(parents=True, exist_ok=True)
    (motrix / "scripts").mkdir(parents=True, exist_ok=True)
    (motrix / "licenses").mkdir(parents=True, exist_ok=True)
    (motrix / "src" / "files" / "web_proxy.py").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    (motrix / "deploy" / "ensure-egress.sh").write_text("#!/bin/sh\necho egress\n", encoding="utf-8")
    (motrix / "deploy" / "patch-web-assets.py").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    (motrix / "scripts" / "control").write_text("#!/bin/sh\necho control\n", encoding="utf-8")
    (motrix / "licenses" / "LICENSE").write_text("MIT\n", encoding="utf-8")
    (motrix / "src" / "ui" / "index.html").write_text("<html><body>motrix</body></html>\n", encoding="utf-8")
    (motrix / "src" / "ui" / "assets" / "window-chrome-CZCTzY6z.js").write_text("console.log('motrix');\n", encoding="utf-8")
    (motrix / "src" / "ui" / "config").write_text('{"title":"Motrix 下载"}\n', encoding="utf-8")
    (motrix / "src" / "ui" / "motrix.cgi").write_text("#!/bin/sh\necho cgi\n", encoding="utf-8")
    (motrix / "src" / "ui" / "icon.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    return minas


class MotrixAdapterTest(unittest.TestCase):
    def test_first_party_motrix_bundle_install_restore_and_uninstall_coexistence(self) -> None:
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
            self.assertIn("motrix", pkg_ids)
            bundle_zip = catalog_dir / "bundles" / "motrix-0.3.30-hub.2.bundle.zip"
            self.assertTrue(bundle_zip.is_file())
            with zipfile.ZipFile(bundle_zip, "r") as zf:
                self.assertIn("runtime/_vendor/hub/services/download_service.py", zf.namelist())

            nas_root = work / "nas-root"
            reg_path = nas_root / "data/plugin/u10001.list"
            reg_path.parent.mkdir(parents=True, exist_ok=True)
            reg_path.write_text(
                json.dumps(
                    {
                        "baidupan": {"status": "running", "info": {"plugin": "baidupan", "id": 1, "port": "9000"}},
                    }
                ),
                encoding="utf-8",
            )

            # Seed persistent motrix state & engine-config
            state_file = nas_root / "data/backup/plugins/motrix/state/download-state.json"
            engine_tok = nas_root / "data/plugin/motrix/engine-config/operator-token"
            state_file.parent.mkdir(parents=True, exist_ok=True)
            engine_tok.parent.mkdir(parents=True, exist_ok=True)
            state_file.write_text('{"tasks": []}\n', encoding="utf-8")
            engine_tok.write_text("motrix_secret_operator_token_123\n", encoding="utf-8")

            pub_key = catalog_dir / "repository-public.pem"
            installer = HubInstaller(
                catalog_dir=catalog_dir,
                public_key=pub_key,
                user_id="u10001",
                root=nas_root,
                execute_system=False,
            )

            for pid in ("devicemanager", "dockerctl", "pcbackup", "motrix"):
                res = installer.install(pid)
                self.assertTrue(res["ok"])
                if pid == "motrix":
                    self.assertEqual(res["version"], "0.3.30-hub.2")

            proxy_unit = (nas_root / "etc/systemd/system/motrix-web-proxy.service").read_text(encoding="utf-8")
            self.assertIn("/data/plugin/motrix/current/server.py", proxy_unit)
            self.assertIn("--unix-socket /run/xiaomi-motrix/http.sock", proxy_unit)
            nginx_conf = (nas_root / "etc/nginx/conf.d/luci/xiaomi-motrix.conf").read_text(encoding="utf-8")
            self.assertIn("^/plugin/u?10001/motrix(?:/|$)", nginx_conf)
            self.assertIn("proxy_pass http://unix:/run/xiaomi-motrix/http.sock;", nginx_conf)
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE((nas_root / "etc/nginx/conf.d/luci/xiaomi-motrix.conf").stat().st_mode), 0o644)
                self.assertEqual(stat.S_IMODE((nas_root / "data/plugin/motrix/gateway-proxy-token").stat().st_mode), 0o600)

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
            self.assertEqual(restore_res["restored"], ["devicemanager", "dockerctl", "motrix", "pcbackup"])

            # Default uninstall stops systemd unit & preserves persistent state and engine-config
            uninstall_cmds: list[list[str]] = []
            with patch.object(installer, "_run_cmd", side_effect=lambda cmd: uninstall_cmds.append(cmd)):
                installer.uninstall("motrix")

            self.assertIn(["systemctl", "disable", "--now", "motrix-web-proxy.service"], uninstall_cmds)
            reg_after_uninstall = json.loads(reg_path.read_text(encoding="utf-8"))
            self.assertNotIn("motrix", reg_after_uninstall)
            self.assertIn("devicemanager", reg_after_uninstall)
            self.assertTrue(state_file.is_file())
            self.assertTrue(engine_tok.is_file())

    def test_motrix_install_rollback_aborts_on_stop_failure(self) -> None:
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
                plugin_ids=["motrix"],
            )

            nas_root = work / "nas-root"
            installer = HubInstaller(
                catalog_dir=catalog_dir,
                public_key=catalog_dir / "repository-public.pem",
                user_id="u10001",
                root=nas_root,
                execute_system=False,
            )

            # Case 1: Pre-start failure (nginx -t fails) rolls back cleanly
            def fail_on_nginx(cmd: list[str]) -> None:
                if cmd == ["nginx", "-t"]:
                    raise HubError("nginx config test failed")

            with patch.object(installer, "_run_cmd", side_effect=fail_on_nginx):
                with self.assertRaises(HubError):
                    installer.install("motrix")

            self.assertFalse((nas_root / "etc/systemd/system/motrix-web-proxy.service").exists())

            # Case 2: Post-start failure where stopping motrix-web-proxy.service fails aborts rollback
            state_target = installer.state_dir / "motrix.json"
            orig_atomic_write = installer_mod.atomic_write_json

            def fail_on_state_write(path: Path, payload: Any, mode: int = 0o644) -> None:
                if path == state_target:
                    raise OSError("disk full writing final state file")
                orig_atomic_write(path, payload, mode=mode)

            def fail_on_stop(cmd: list[str]) -> None:
                if cmd == ["systemctl", "stop", "motrix-web-proxy.service"]:
                    raise HubError("systemctl failed: stop timed out")

            with (
                patch.object(installer, "_run_cmd", side_effect=fail_on_stop),
                patch("hub.installer.atomic_write_json", side_effect=fail_on_state_write),
            ):
                with self.assertRaises(HubError) as ctx:
                    installer.install("motrix")

            self.assertIn("rollback was aborted", str(ctx.exception))
            self.assertTrue((nas_root / "etc/systemd/system/motrix-web-proxy.service").is_file())


if __name__ == "__main__":
    unittest.main()

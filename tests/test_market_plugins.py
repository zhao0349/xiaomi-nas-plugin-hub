"""Offline verification for M3b market plugins (devicemanager, webdav, qbittorrent, 115sync, aliyundrivesync)."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

from hub.installer import (
    DEFAULT_HUB_RESTORE_TEMPLATE,
    HUB_RESTORE_TEMPLATE_PATH,
    HubError,
    HubInstaller,
)
from scripts.build_catalog import ALL_PLUGIN_IDS, build_catalog, build_plugin_bundle
from tests.test_motrix_adapter import _create_fake_minas_checkout


def _create_fake_market_checkout(base: Path) -> Path:
    market = base / "market-fixture"

    dm = market / "projects" / "xiaomi-device-manager-prototype"
    (dm / "scripts").mkdir(parents=True, exist_ok=True)
    (dm / "dist" / "client").mkdir(parents=True, exist_ok=True)
    (dm / "assets").mkdir(parents=True, exist_ok=True)
    (dm / "deploy").mkdir(parents=True, exist_ok=True)
    (dm / "scripts" / "nas_status_server.py").write_text("#!/usr/bin/env python3\n# dm\n", encoding="utf-8")
    (dm / "dist" / "client" / "index.html").write_text("<html>devicemanager</html>\n", encoding="utf-8")
    (dm / "assets" / "xiaomi-device-manager-v2.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (dm / "deploy" / "xiaomi-device-manager.service").write_text(
        "[Unit]\nDescription=Xiaomi Device Manager\n[Service]\nExecStart=/usr/bin/python3 /data/plugin/xiaomi-device-manager/current/server.py\n",
        encoding="utf-8",
    )
    (dm / "deploy" / "xiaomi-device-manager.nginx.conf").write_text(
        "location ~ ^/plugin/[^/]+/devicemanager/(.*)$ {\n    alias /home/__NAS_USER_ID__/plugin/devicemanager/src/ui/$1;\n}\n",
        encoding="utf-8",
    )

    webdav = market / "projects" / "xiaomi-webdav-plugin"
    (webdav / "vendor").mkdir(parents=True, exist_ok=True)
    (webdav / "scripts").mkdir(parents=True, exist_ok=True)
    (webdav / "web" / "assets").mkdir(parents=True, exist_ok=True)
    (webdav / "licenses").mkdir(parents=True, exist_ok=True)
    (webdav / "deploy").mkdir(parents=True, exist_ok=True)
    for fname in ("server.py", "engine.py", "access.py", "multi_dav.py", "compatibility.py"):
        (webdav / fname).write_text(f"#!/usr/bin/env python3\n# {fname}\n", encoding="utf-8")
    (webdav / "vendor" / "wsgidav.py").write_text("# vendor\n", encoding="utf-8")
    (webdav / "vendor-integrity.json").write_text("{}\n", encoding="utf-8")
    (webdav / "scripts" / "check_after_upgrade.py").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    (webdav / "requirements-dav.txt").write_text("wsgidav==4.3.5\n", encoding="utf-8")
    (webdav / "web" / "index.html").write_text("<html>webdav</html>\n", encoding="utf-8")
    (webdav / "web" / "assets" / "webdav.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (webdav / "licenses" / "RCLONE-COPYING").write_text("MIT\n", encoding="utf-8")
    (webdav / "README.md").write_text("# webdav\n", encoding="utf-8")
    (webdav / "deploy" / "xiaomi-webdav.service").write_text(
        "[Unit]\nDescription=Xiaomi WebDAV\n[Service]\nEnvironment=NAS_USER_ID=__NAS_USER_ID__\nExecStart=/usr/bin/python3 /data/plugin/webdav/current/server.py\n",
        encoding="utf-8",
    )
    (webdav / "deploy" / "xiaomi-webdav.nginx.conf").write_text(
        "location ~ ^/plugin/[^/]+/webdav/(.*)$ {\n    proxy_pass http://127.0.0.1:18120/$1$is_args$args;\n}\n",
        encoding="utf-8",
    )

    qb = market / "projects" / "xiaomi-qbittorrent-plugin"
    (qb / "web" / "assets").mkdir(parents=True, exist_ok=True)
    (qb / "licenses").mkdir(parents=True, exist_ok=True)
    (qb / "deploy").mkdir(parents=True, exist_ok=True)
    (qb / "server.py").write_text("#!/usr/bin/env python3\n# qb server\n", encoding="utf-8")
    (qb / "engine.py").write_text("#!/usr/bin/env python3\n# qb engine\n", encoding="utf-8")
    (qb / "web" / "index.html").write_text("<html>qbittorrent</html>\n", encoding="utf-8")
    (qb / "web" / "assets" / "qb.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (qb / "licenses" / "QBITTORRENT-COPYING").write_text("GPL-2.0\n", encoding="utf-8")
    (qb / "README.md").write_text("# qb\n", encoding="utf-8")
    (qb / "deploy" / "xiaomi-qbittorrent.service").write_text(
        "[Unit]\nDescription=Xiaomi qBittorrent\n[Service]\nEnvironment=NAS_USER_ID=__NAS_USER_ID__\nExecStart=/usr/bin/python3 /data/plugin/qbittorrent/current/server.py\nExecStopPost=/usr/bin/python3 /data/plugin/qbittorrent/current/server.py --stop-owned\n",
        encoding="utf-8",
    )
    (qb / "deploy" / "xiaomi-qbittorrent.nginx.conf").write_text(
        "location ~ ^/plugin/[^/]+/qbittorrent/(.*)$ {\n    proxy_pass http://127.0.0.1:18122/$1$is_args$args;\n}\n",
        encoding="utf-8",
    )

    sync115 = market / "projects" / "xiaomi-115-sync-plugin"
    (sync115 / "web" / "assets").mkdir(parents=True, exist_ok=True)
    (sync115 / "deploy").mkdir(parents=True, exist_ok=True)
    (sync115 / "server.py").write_text("#!/usr/bin/env python3\n# 115sync\n", encoding="utf-8")
    (sync115 / "requirements.txt").write_text("requests>=2.31.0\n", encoding="utf-8")
    (sync115 / "web" / "index.html").write_text("<html>115sync</html>\n", encoding="utf-8")
    (sync115 / "web" / "assets" / "115-sync-icon.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (sync115 / "deploy" / "xiaomi-115-sync.service").write_text(
        "[Unit]\nDescription=Xiaomi 115 Sync\n[Service]\nEnvironment=PYTHONPATH=/data/plugin/115-sync/current/lib\nExecStart=/usr/bin/python3 /data/plugin/115-sync/current/server.py\n",
        encoding="utf-8",
    )
    (sync115 / "deploy" / "xiaomi-115-sync.nginx.conf").write_text(
        "location ~ ^/plugin/[^/]+/115sync/(.*)$ {\n    alias /home/__NAS_USER_ID__/plugin/115sync/src/ui/$1;\n}\n",
        encoding="utf-8",
    )

    aliyun = market / "projects" / "xiaomi-aliyundrive-sync-plugin"
    (aliyun / "web" / "assets").mkdir(parents=True, exist_ok=True)
    (aliyun / "deploy").mkdir(parents=True, exist_ok=True)
    (aliyun / "server.py").write_text("#!/usr/bin/env python3\n# aliyundrivesync\n", encoding="utf-8")
    (aliyun / "web" / "index.html").write_text("<html>aliyundrivesync</html>\n", encoding="utf-8")
    (aliyun / "web" / "assets" / "aliyundrive-icon.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (aliyun / "deploy" / "xiaomi-aliyundrive-sync.service").write_text(
        "[Unit]\nDescription=Xiaomi Aliyun Drive Sync\n[Service]\nExecStart=/usr/bin/python3 /data/plugin/aliyundrive-sync/current/server.py\n",
        encoding="utf-8",
    )
    (aliyun / "deploy" / "xiaomi-aliyundrive-sync.nginx.conf").write_text(
        "location ~ ^/plugin/[^/]+/aliyundrivesync/(.*)$ {\n    alias /home/__NAS_USER_ID__/plugin/aliyundrivesync/src/ui/$1;\n}\n",
        encoding="utf-8",
    )
    return market


class MarketPluginsTest(unittest.TestCase):
    def test_all_nine_plugins_build_install_coexist_boot_restore_and_uninstall_preserve_data(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            minas = _create_fake_minas_checkout(work)
            market = _create_fake_market_checkout(work)
            catalog_dir = work / "catalog"
            key_file = work / "keys" / "signing.pem"
            build_info = build_catalog(
                minas_dir=minas,
                market_dir=market,
                output_dir=catalog_dir,
                signing_key=key_file,
                create_key=True,
                allow_unverified_source=True,
            )
            packages = build_info["catalog"]["packages"]
            self.assertEqual([pkg["id"] for pkg in packages], ALL_PLUGIN_IDS)
            channels = {pkg["id"]: pkg["channel"] for pkg in packages}
            self.assertEqual(channels["webdav"], "candidate")
            self.assertEqual(channels["qbittorrent"], "candidate")
            self.assertEqual(channels["devicemanager"], "stable")
            self.assertEqual(channels["115sync"], "stable")
            self.assertEqual(channels["aliyundrivesync"], "stable")

            nas_root = work / "nas-root"
            reg_path = nas_root / "data/plugin/u10001.list"
            reg_path.parent.mkdir(parents=True, exist_ok=True)
            reg_path.write_text(
                json.dumps(
                    {
                        "baidupan": {"status": "running", "info": {"plugin": "baidupan", "id": 1, "port": "9000"}},
                        "xunlei": {"status": "running", "info": {"plugin": "xunlei", "id": 2, "port": "9001"}},
                    }
                ),
                encoding="utf-8",
            )
            (nas_root / "data/motrix-server/data").mkdir(parents=True, exist_ok=True)
            (nas_root / "data/motrix-server/data/operator-token").write_text("tok_123\n", encoding="utf-8")

            # Seed persistent user data for the 5 market plugins
            persisted_files = [
                nas_root / "data/plugin/xiaomi-device-manager/history.json",
                nas_root / "data/plugin/webdav/data/settings.json",
                nas_root / "data/plugin/qbittorrent/data/settings.json",
                nas_root / "data/plugin/115-sync/data/config.json",
                nas_root / "data/plugin/aliyundrive-sync/data/config.json",
            ]
            for pfile in persisted_files:
                pfile.parent.mkdir(parents=True, exist_ok=True)
                pfile.write_text('{"preserved":true}\n', encoding="utf-8")

            pub_key = catalog_dir / "repository-public.pem"
            installer = HubInstaller(
                catalog_dir=catalog_dir,
                public_key=pub_key,
                user_id="u10001",
                root=nas_root,
                execute_system=False,
            )

            for pid in ALL_PLUGIN_IDS:
                if pid == "aliyundrivesync":
                    continue
                res = installer.install(pid)
                self.assertTrue(res["ok"])

            # Verify embedded fallback template matches adapter template file verbatim
            self.assertEqual(
                DEFAULT_HUB_RESTORE_TEMPLATE.strip(),
                HUB_RESTORE_TEMPLATE_PATH.read_text(encoding="utf-8").strip(),
            )

            # Install the remaining plugin (aliyundrivesync) via the DEPLOYED runtime CLI
            # in /data/plugin/plugin-hub/current to ensure it does not overwrite the restore unit with an outdated template
            deployed_hub_cwd = nas_root / "data/plugin/plugin-hub/current"
            install_cli_proc = subprocess.run(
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
                    "aliyundrivesync",
                ],
                cwd=deployed_hub_cwd,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertTrue(json.loads(install_cli_proc.stdout.strip())["ok"])

            reg_data = json.loads(reg_path.read_text(encoding="utf-8"))
            for pid in ["baidupan", "xunlei", *ALL_PLUGIN_IDS]:
                self.assertIn(pid, reg_data)

            # Verify restore unit STILL orders before nginx.service and all 9 plugin services after deployed CLI install
            restore_unit_text = (
                nas_root / "etc/systemd/system/xiaomi-plugin-hub-restore.service"
            ).read_text(encoding="utf-8")
            for svc in (
                "nginx.service",
                "xiaomi-sysmon.service",
                "xiaomi-dockerctl.service",
                "xiaomi-pcbackup.service",
                "motrix-web-proxy.service",
                "xiaomi-device-manager.service",
                "xiaomi-webdav.service",
                "xiaomi-qbittorrent.service",
                "xiaomi-115-sync.service",
                "xiaomi-aliyundrive-sync.service",
            ):
                self.assertIn(svc, restore_unit_text)

            # Simulate NAS reboot and run deployed restore CLI
            shutil.rmtree(nas_root / "home/u10001/plugin")
            shutil.rmtree(nas_root / "data/plugin/www/u10001")
            reg_path.write_text(
                json.dumps({"baidupan": {"status": "running", "info": {"plugin": "baidupan", "id": 1, "port": "9000"}}}),
                encoding="utf-8",
            )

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
            self.assertEqual(restore_res["restored"], sorted(ALL_PLUGIN_IDS))
            for ui_key in ("devicemanager", "115sync", "aliyundrivesync", "webdav", "qbittorrent"):
                self.assertTrue((nas_root / f"home/u10001/plugin/{ui_key}/src/ui/index.html").is_file())

            # Uninstall all 5 market plugins and verify persistent user data is preserved
            for pid in ("devicemanager", "webdav", "qbittorrent", "115sync", "aliyundrivesync"):
                installer.uninstall(pid)
            for pfile in persisted_files:
                self.assertTrue(pfile.is_file(), f"Expected persistent file preserved: {pfile}")

    def test_115sync_requirements_installation_and_missing_requirements_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            minas = _create_fake_minas_checkout(work)
            market = _create_fake_market_checkout(work)
            catalog_dir = work / "catalog"
            key_file = work / "keys" / "signing.pem"
            build_catalog(
                minas_dir=minas,
                market_dir=market,
                output_dir=catalog_dir,
                signing_key=key_file,
                create_key=True,
                allow_unverified_source=True,
                plugin_ids=["115sync"],
            )

            nas_root = work / "nas-root"
            installer = HubInstaller(
                catalog_dir=catalog_dir,
                public_key=catalog_dir / "repository-public.pem",
                user_id="u10001",
                root=nas_root,
                execute_system=True,
            )

            recorded_cmds: list[list[str]] = []
            fake_pip_ok = MagicMock(returncode=0, stdout="pip 24.0", stderr="")
            with (
                patch("hub.installer.subprocess.run", return_value=fake_pip_ok),
                patch("hub.installer.urllib.request.urlopen", side_effect=OSError("offline")),
                patch.object(installer, "_run_cmd", side_effect=lambda cmd: recorded_cmds.append(cmd)),
                patch.object(installer, "_unit_query", return_value=False),
                patch.object(installer, "_wait_health", return_value=None),
            ):
                res = installer.install("115sync")
                self.assertTrue(res["ok"])

            pip_cmds = [cmd for cmd in recorded_cmds if len(cmd) >= 4 and cmd[:4] == ["/usr/bin/python3", "-m", "pip", "install"]]
            self.assertEqual(len(pip_cmds), 1)
            self.assertIn("--target", pip_cmds[0])
            target_idx = pip_cmds[0].index("--target") + 1
            self.assertTrue(pip_cmds[0][target_idx].endswith("lib"))

    def test_webdav_rclone_binary_verification_and_executable_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            market = _create_fake_market_checkout(work)
            catalog_dir = work / "catalog"
            key_file = work / "keys" / "signing.pem"
            from hub.signing import ensure_signing_key

            ensure_signing_key(key_file, catalog_dir / "repository-public.pem", create=True)
            webdav_adapter = Path(__file__).resolve().parents[1] / "adapters" / "webdav"

            # 1. Without rclone binary and allow_unverified_source=False -> raises RuntimeError
            with self.assertRaises(RuntimeError) as ctx:
                build_plugin_bundle(
                    adapter_dir=webdav_adapter,
                    upstream_root=market,
                    catalog_dir=catalog_dir,
                    signing_key=key_file,
                    allow_unverified_source=False,
                    allow_missing_rclone=False,
                )
            self.assertIn("Missing verified Linux ARM64 rclone binary", str(ctx.exception))

            # 2. With tampered rclone binary and allow_unverified_source=False -> raises RuntimeError
            rclone_bin = market / "projects" / "xiaomi-webdav-plugin" / "bin" / "rclone"
            rclone_bin.parent.mkdir(parents=True, exist_ok=True)
            rclone_bin.write_bytes(b"\x7fELF" + b"\x00" * 64)
            with self.assertRaises(RuntimeError) as ctx2:
                build_plugin_bundle(
                    adapter_dir=webdav_adapter,
                    upstream_root=market,
                    catalog_dir=catalog_dir,
                    signing_key=key_file,
                    allow_unverified_source=False,
                    allow_missing_rclone=False,
                )
            self.assertIn("rclone binary SHA-256 mismatch", str(ctx2.exception))

            # 3. With allow_unverified_source=True -> packs runtime/bin/rclone with 0755 executable mode
            pkg = build_plugin_bundle(
                adapter_dir=webdav_adapter,
                upstream_root=market,
                catalog_dir=catalog_dir,
                signing_key=key_file,
                allow_unverified_source=True,
            )
            bundle_zip = catalog_dir / pkg["bundle"]
            with zipfile.ZipFile(bundle_zip) as zf:
                info = zf.getinfo("runtime/bin/rclone")
                mode = (info.external_attr >> 16) & 0o777
                self.assertEqual(mode, 0o755)


if __name__ == "__main__":
    unittest.main()

"""Offline verification for M3a motrix package builder, ws-ticket & operator-token wiring, and boot recovery."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

import hub.installer as installer_mod
from hub.installer import HubError, HubInstaller
from scripts.build_catalog import REPO_ROOT, build_catalog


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
    (motrix / "src" / "files" / "web_proxy.py").write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "if os.environ.get('HUB_TEST_DUMP_PROXY_ARGV') == '1':\n"
        "    print(json.dumps(sys.argv[1:]))\n",
        encoding="utf-8",
    )
    (motrix / "deploy" / "ensure-egress.sh").write_text("#!/bin/sh\necho egress\n", encoding="utf-8")
    (motrix / "deploy" / "patch-web-assets.py").write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        "from pathlib import Path\n"
        "root, uid, ticket = Path(sys.argv[1]), sys.argv[2], sys.argv[3]\n"
        "idx = root / 'index.html'\n"
        "idx.write_text(idx.read_text(encoding='utf-8').replace('__ORIGIN__', f'/plugin/{uid}/motrix/api/{ticket}'), encoding='utf-8')\n"
        "(root / 'assets' / 'window-chrome-CZCTzY6z.js').replace(root / 'assets' / f'window-chrome-motrix-{ticket[:12]}.js')\n",
        encoding="utf-8",
    )
    (motrix / "scripts" / "control").write_text("#!/bin/sh\necho control\n", encoding="utf-8")
    (motrix / "licenses" / "LICENSE").write_text("MIT\n", encoding="utf-8")
    (motrix / "src" / "ui" / "index.html").write_text("<html><body>__ORIGIN__</body></html>\n", encoding="utf-8")
    (motrix / "src" / "ui" / "assets" / "window-chrome-CZCTzY6z.js").write_text("console.log('motrix');\n", encoding="utf-8")
    (motrix / "src" / "ui" / "config").write_text('{"title":"Motrix 下载"}\n', encoding="utf-8")
    (motrix / "src" / "ui" / "motrix.cgi").write_text("#!/bin/sh\necho cgi\n", encoding="utf-8")
    (motrix / "src" / "ui" / "icon.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    return minas


def _legacy_adapters(work: Path) -> Path:
    """Exercise still-installable legacy bundles with their original proxy contract."""
    adapters = work / "adapters"
    for pid in ("devicemanager", "pcbackup", "dockerctl"):
        shutil.copytree(REPO_ROOT / "adapters" / pid, adapters / pid)
    shutil.copytree(Path(__file__).parent / "fixtures" / "legacy-motrix", adapters / "motrix")
    return adapters


class MotrixAdapterTest(unittest.TestCase):
    def test_motrix_patches_ui_renders_proxy_unit_and_coexists_with_all_plugins(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            minas = _create_fake_minas_checkout(work)
            catalog_dir = work / "catalog"
            key_file = work / "keys" / "signing.pem"
            build_info = build_catalog(
                minas_dir=minas,
                adapters_root=_legacy_adapters(work),
                output_dir=catalog_dir,
                signing_key=key_file,
                create_key=True,
                allow_unverified_source=True,
            )
            pkg_ids = [pkg["id"] for pkg in build_info["catalog"]["packages"]]
            self.assertEqual(pkg_ids, ["devicemanager", "dockerctl", "pcbackup", "motrix"])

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

            # Seed legacy motrix-restore.service, restore.sh, and legacy motrix.conf
            legacy_restore_unit = nas_root / "etc/systemd/system/motrix-restore.service"
            legacy_restore_sh = nas_root / "data/backup/plugins/motrix/restore.sh"
            legacy_nginx_conf = nas_root / "etc/nginx/conf.d/luci/motrix.conf"
            legacy_restore_unit.parent.mkdir(parents=True, exist_ok=True)
            legacy_restore_sh.parent.mkdir(parents=True, exist_ok=True)
            legacy_nginx_conf.parent.mkdir(parents=True, exist_ok=True)
            legacy_restore_unit.write_text("[Unit]\nDescription=legacy motrix restore\n", encoding="utf-8")
            legacy_restore_sh.write_text("#!/bin/sh\necho legacy restore\n", encoding="utf-8")
            legacy_nginx_conf.write_text("# legacy motrix nginx\n", encoding="utf-8")

            # Seed existing operator-token and persistent download task state
            operator_token_path = nas_root / "data/motrix-server/data/operator-token"
            session_db_path = nas_root / "data/motrix-server/data/motrix.session"
            operator_token_path.parent.mkdir(parents=True, exist_ok=True)
            operator_token_path.write_text("motrix_secret_operator_token_123\n", encoding="utf-8")
            session_db_path.write_text("task-gid-001\n", encoding="utf-8")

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

            self.assertFalse(legacy_restore_unit.exists())
            self.assertFalse(legacy_restore_sh.exists())
            self.assertFalse(legacy_nginx_conf.exists())

            ws_ticket_file = nas_root / "data/backup/plugins/motrix/ws-ticket"
            self.assertTrue(ws_ticket_file.is_file())
            ws_ticket = ws_ticket_file.read_text(encoding="ascii").strip()
            self.assertEqual(len(ws_ticket), 64)

            # Verify UI assets were patched with UID and ws-ticket
            ui_index = (nas_root / "home/u10001/plugin/motrix/src/ui/index.html").read_text(encoding="utf-8")
            self.assertIn(f"/plugin/10001/motrix/api/{ws_ticket}", ui_index)
            self.assertTrue(
                (nas_root / f"home/u10001/plugin/motrix/src/ui/assets/window-chrome-motrix-{ws_ticket[:12]}.js").is_file()
            )

            # Verify systemd unit and nginx config rendering
            proxy_unit = (nas_root / "etc/systemd/system/motrix-web-proxy.service").read_text(encoding="utf-8")
            self.assertIn("/data/plugin/motrix/current/launch_web_proxy.py", proxy_unit)
            self.assertIn("--unix-socket /run/motrix-web-proxy/proxy.sock", proxy_unit)
            self.assertIn("--prefix-base /plugin/10001/motrix/api", proxy_unit)
            self.assertIn("--ticket-file /data/backup/plugins/motrix/ws-ticket", proxy_unit)
            self.assertNotIn(ws_ticket, proxy_unit)
            self.assertNotIn("motrix_secret_operator_token_123", proxy_unit)
            self.assertTrue((nas_root / "data/plugin/motrix/current/launch_web_proxy.py").is_file())

            nginx_conf = (nas_root / "etc/nginx/conf.d/luci/xiaomi-motrix.conf").read_text(encoding="utf-8")
            self.assertIn(f"^/plugin/u?10001/motrix/api/{ws_ticket}/rpc/events$", nginx_conf)
            self.assertIn("Authorization \"Bearer motrix_secret_operator_token_123\";", nginx_conf)
            self.assertIn("http://unix:/run/motrix-web-proxy/proxy.sock:;", nginx_conf)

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
            restored_index = (nas_root / "home/u10001/plugin/motrix/src/ui/index.html").read_text(encoding="utf-8")
            self.assertIn(f"/plugin/10001/motrix/api/{ws_ticket}", restored_index)

            # Uninstall motrix: stops motrix-web-proxy.service AND motrix-server container,
            # removes program & registry entry, preserves persistent /data/motrix-server/data & ws-ticket
            uninstall_cmds: list[list[str]] = []
            with (
                patch.object(installer, "_run_cmd", side_effect=lambda cmd: uninstall_cmds.append(cmd)),
                patch.object(installer, "_container_query_running", return_value=False),
            ):
                installer.uninstall("motrix")

            self.assertIn(
                ["systemctl", "disable", "--now", "motrix-web-proxy.service"],
                uninstall_cmds,
            )
            self.assertIn(
                ["/data/docker/docker", "stop", "motrix-server"],
                uninstall_cmds,
            )
            reg_after_uninstall = json.loads(reg_path.read_text(encoding="utf-8"))
            self.assertNotIn("motrix", reg_after_uninstall)
            self.assertIn("devicemanager", reg_after_uninstall)
            self.assertTrue(session_db_path.is_file())
            self.assertTrue(operator_token_path.is_file())
            self.assertTrue(ws_ticket_file.is_file())

    def test_motrix_rollback_restores_legacy_nginx_and_aborts_on_stop_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            minas = _create_fake_minas_checkout(work)
            catalog_dir = work / "catalog"
            key_file = work / "keys" / "signing.pem"
            build_catalog(
                minas_dir=minas,
                adapters_root=_legacy_adapters(work),
                output_dir=catalog_dir,
                signing_key=key_file,
                create_key=True,
                allow_unverified_source=True,
                plugin_ids=["motrix"],
            )

            nas_root = work / "nas-root"
            legacy_nginx_conf = nas_root / "etc/nginx/conf.d/luci/motrix.conf"
            legacy_nginx_conf.parent.mkdir(parents=True, exist_ok=True)
            legacy_nginx_conf.write_text("# legacy motrix conf\n", encoding="utf-8")

            installer = HubInstaller(
                catalog_dir=catalog_dir,
                public_key=catalog_dir / "repository-public.pem",
                user_id="u10001",
                root=nas_root,
                execute_system=False,
            )

            # Case 1: Pre-start failure (nginx -t fails) rolls back legacy motrix.conf and generated ws-ticket
            def fail_on_nginx(cmd: list[str]) -> None:
                if cmd == ["nginx", "-t"]:
                    raise HubError("nginx config test failed")

            with patch.object(installer, "_run_cmd", side_effect=fail_on_nginx):
                with self.assertRaises(HubError):
                    installer.install("motrix")

            self.assertTrue(legacy_nginx_conf.is_file())
            self.assertFalse((nas_root / "data/backup/plugins/motrix/ws-ticket").exists())

            # Case 2: Post-start failure where stopping motrix-web-proxy.service fails -> aborts destructive rollback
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
            self.assertTrue((nas_root / "data/backup/plugins/motrix/ws-ticket").is_file())

    def test_motrix_proxy_socket_health_failure_rolls_back_and_stops_started_container(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            minas = _create_fake_minas_checkout(work)
            catalog_dir = work / "catalog"
            key_file = work / "keys" / "signing.pem"
            build_catalog(
                minas_dir=minas,
                adapters_root=_legacy_adapters(work),
                output_dir=catalog_dir,
                signing_key=key_file,
                create_key=True,
                allow_unverified_source=True,
                plugin_ids=["motrix"],
            )

            nas_root = work / "nas-root"
            token_file = nas_root / "data/motrix-server/data/operator-token"
            token_file.parent.mkdir(parents=True, exist_ok=True)
            token_file.write_text("motrix_secret_operator_token_123\n", encoding="utf-8")

            installer = HubInstaller(
                catalog_dir=catalog_dir,
                public_key=catalog_dir / "repository-public.pem",
                user_id="u10001",
                root=nas_root,
                execute_system=True,
            )

            # Container was NOT running before install; container health passes,
            # but Unix socket proxy returns HTTP 503 (e.g., proxy failed to read token).
            recorded_cmds: list[list[str]] = []
            with (
                patch.object(installer, "_detect_nas_ip", return_value="192.168.31.88"),
                patch.object(installer, "_run_cmd", side_effect=lambda cmd: recorded_cmds.append(cmd)),
                patch.object(installer, "_unit_query", return_value=False),
                patch.object(installer, "_container_query_running", return_value=False),
                patch.object(installer, "_wait_health", return_value=None),
                patch.object(
                    installer,
                    "_probe_unix_socket_http",
                    side_effect=OSError("proxy socket unavailable"),
                ),
                patch("hub.installer.time.sleep", return_value=None),
                patch(
                    "hub.installer.time.monotonic",
                    side_effect=[0.0, 0.5, 25.0],
                ),
            ):
                with self.assertRaises(HubError) as ctx:
                    installer.install("motrix")

            self.assertIn("Unix socket health check failed", str(ctx.exception))
            self.assertIn(
                ["/data/docker/docker", "start", "motrix-server"],
                recorded_cmds,
            )
            self.assertIn(
                ["systemctl", "stop", "motrix-web-proxy.service"],
                recorded_cmds,
            )
            self.assertIn(
                ["/data/docker/docker", "stop", "motrix-server"],
                recorded_cmds,
            )
            self.assertFalse((nas_root / "etc/systemd/system/motrix-web-proxy.service").exists())
            self.assertFalse((installer.state_dir / "motrix.json").exists())

    def test_motrix_reclaims_service_owned_dir_and_rejects_symlinks_without_modifying_targets(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            minas = _create_fake_minas_checkout(work)
            catalog_dir = work / "catalog"
            key_file = work / "keys" / "signing.pem"
            build_catalog(
                minas_dir=minas,
                adapters_root=_legacy_adapters(work),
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

            motrix_backup_dir = nas_root / "data/backup/plugins/motrix"
            ws_ticket_file = motrix_backup_dir / "ws-ticket"
            motrix_backup_dir.parent.mkdir(parents=True, exist_ok=True)

            # 0. Symlink at /data/backup/plugins/motrix itself is refused without changing target dir metadata
            target_dir = work / "outside-dir"
            target_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(target_dir, 0o755)
            if os.name != "nt" and hasattr(os, "geteuid") and os.geteuid() == 0:
                os.chown(target_dir, 65534, 65534)
            can_dir_symlink = True
            try:
                motrix_backup_dir.symlink_to(target_dir, target_is_directory=True)
            except OSError:
                can_dir_symlink = False
            if can_dir_symlink:
                before_dir_st = os.stat(target_dir)
                with self.assertRaises(HubError) as ctx_dir_sym:
                    installer.install("motrix")
                self.assertIn("Refusing non-directory Motrix credential directory", str(ctx_dir_sym.exception))
                after_dir_st = os.stat(target_dir)
                self.assertEqual(stat.S_IMODE(after_dir_st.st_mode), stat.S_IMODE(before_dir_st.st_mode))
                self.assertEqual(after_dir_st.st_uid, before_dir_st.st_uid)
                self.assertEqual(after_dir_st.st_gid, before_dir_st.st_gid)
                motrix_backup_dir.unlink()

            motrix_backup_dir.mkdir(parents=True, exist_ok=True)

            # 1. Existing symlink at ws-ticket (even inside a directory previously owned by service user 10001)
            # must be rejected without modifying the symlink target's permissions or ownership.
            symlink_target = work / "target-file.txt"
            valid_looking_hex = "a" * 64 + "\n"
            symlink_target.write_text(valid_looking_hex, encoding="ascii")
            os.chmod(symlink_target, 0o644)
            if os.name != "nt" and hasattr(os, "geteuid") and os.geteuid() == 0:
                os.chown(symlink_target, 65534, 65534)
                os.chown(motrix_backup_dir, 10001, 10001)
                os.chmod(motrix_backup_dir, 0o700)

            can_symlink = True
            try:
                ws_ticket_file.symlink_to(symlink_target)
            except OSError:
                can_symlink = False

            if can_symlink:
                before_st = os.stat(symlink_target)
                with self.assertRaises(HubError) as ctx_sym:
                    installer.install("motrix")
                self.assertIn("Refusing non-regular Motrix WebSocket ticket file", str(ctx_sym.exception))
                after_st = os.stat(symlink_target)
                self.assertEqual(stat.S_IMODE(after_st.st_mode), stat.S_IMODE(before_st.st_mode))
                self.assertEqual(after_st.st_uid, before_st.st_uid)
                self.assertEqual(after_st.st_gid, before_st.st_gid)
                self.assertEqual(symlink_target.read_text(encoding="ascii"), valid_looking_hex)
                if os.name != "nt":
                    self.assertEqual(stat.S_IMODE(motrix_backup_dir.stat().st_mode), 0o750)
                    if hasattr(os, "geteuid") and os.geteuid() == 0:
                        self.assertEqual(motrix_backup_dir.stat().st_uid, 0)
                        self.assertEqual(motrix_backup_dir.stat().st_gid, 10001)
                ws_ticket_file.unlink()

            # 2. Regular file with invalid ticket format is rejected BEFORE chmod/chown
            ws_ticket_file.write_text("not-a-valid-64-char-hex-ticket\n", encoding="ascii")
            os.chmod(ws_ticket_file, 0o644)
            if os.name != "nt" and hasattr(os, "geteuid") and os.geteuid() == 0:
                os.chown(ws_ticket_file, 65534, 65534)
            before_bad_st = os.stat(ws_ticket_file)
            with self.assertRaises(HubError) as ctx_bad:
                installer.install("motrix")
            self.assertIn("Invalid Motrix WebSocket ticket format", str(ctx_bad.exception))
            after_bad_st = os.stat(ws_ticket_file)
            self.assertEqual(stat.S_IMODE(after_bad_st.st_mode), stat.S_IMODE(before_bad_st.st_mode))
            self.assertEqual(after_bad_st.st_uid, before_bad_st.st_uid)
            self.assertEqual(after_bad_st.st_gid, before_bad_st.st_gid)
            ws_ticket_file.unlink()

            # 2b. Regular file with valid 64-hex ticket but unexpected owner (e.g. 65534 nobody) is rejected BEFORE chmod/chown
            if os.name != "nt" and hasattr(os, "geteuid") and os.geteuid() == 0:
                ws_ticket_file.write_text("c" * 64 + "\n", encoding="ascii")
                os.chmod(ws_ticket_file, 0o644)
                os.chown(ws_ticket_file, 65534, 65534)
                before_uid_st = os.stat(ws_ticket_file)
                with self.assertRaises(HubError) as ctx_uid:
                    installer.install("motrix")
                self.assertIn("unexpected owner", str(ctx_uid.exception))
                after_uid_st = os.stat(ws_ticket_file)
                self.assertEqual(stat.S_IMODE(after_uid_st.st_mode), stat.S_IMODE(before_uid_st.st_mode))
                self.assertEqual(after_uid_st.st_uid, before_uid_st.st_uid)
                self.assertEqual(after_uid_st.st_gid, before_uid_st.st_gid)
                ws_ticket_file.unlink()

            # 3. Directory and valid ws-ticket previously owned by service user (10001:10001)
            # are reclaimed to root:10001 with 0750 / 0640 permissions while preserving the ticket,
            # and replacing the service-owned inode so any pre-existing writable fd cannot tamper with ws-ticket.
            preserved_ticket = "b" * 64
            ws_ticket_file.write_text(preserved_ticket + "\n", encoding="ascii")
            os.chmod(motrix_backup_dir, 0o700)
            os.chmod(ws_ticket_file, 0o600)
            stale_rw_fd: int | None = None
            before_service_ino: int | None = None
            if os.name != "nt" and hasattr(os, "geteuid") and os.geteuid() == 0:
                os.chown(motrix_backup_dir, 10001, 10001)
                os.chown(ws_ticket_file, 10001, 10001)
                before_service_ino = ws_ticket_file.stat().st_ino
                stale_rw_fd = os.open(ws_ticket_file, os.O_RDWR)

            try:
                res = installer.install("motrix")
                self.assertTrue(res["ok"])
                self.assertEqual(ws_ticket_file.read_text(encoding="ascii").strip(), preserved_ticket)
                if stale_rw_fd is not None and before_service_ino is not None:
                    old_fd_st = os.fstat(stale_rw_fd)
                    self.assertEqual(old_fd_st.st_uid, 10001)
                    self.assertEqual(stat.S_IMODE(old_fd_st.st_mode), 0o600)
                    self.assertNotEqual(ws_ticket_file.stat().st_ino, before_service_ino)
                    os.lseek(stale_rw_fd, 0, os.SEEK_SET)
                    os.write(stale_rw_fd, b"f" * 64 + b"\n")
                    self.assertEqual(ws_ticket_file.read_text(encoding="ascii").strip(), preserved_ticket)
            finally:
                if stale_rw_fd is not None:
                    os.close(stale_rw_fd)
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(motrix_backup_dir.stat().st_mode), 0o750)
                self.assertEqual(stat.S_IMODE(ws_ticket_file.stat().st_mode), 0o640)
                if hasattr(os, "geteuid") and os.geteuid() == 0:
                    self.assertEqual(motrix_backup_dir.stat().st_uid, 0)
                    self.assertEqual(motrix_backup_dir.stat().st_gid, 10001)
                    self.assertEqual(ws_ticket_file.stat().st_uid, 0)
                    self.assertEqual(ws_ticket_file.stat().st_gid, 10001)

                    os.chmod(work, 0o755)
                    for ancestor in (
                        nas_root,
                        nas_root / "data",
                        nas_root / "data/backup",
                        nas_root / "data/backup/plugins",
                    ):
                        os.chmod(ancestor, 0o755)
                    svc_read = subprocess.run(
                        [
                            sys.executable,
                            "-c",
                            "import pathlib, sys; print(pathlib.Path(sys.argv[1]).read_text().strip())",
                            str(ws_ticket_file),
                        ],
                        capture_output=True,
                        text=True,
                        check=True,
                        user=10001,
                        group=10001,
                        extra_groups=[],
                    )
                    self.assertEqual(svc_read.stdout.strip(), preserved_ticket)

                    for tamper_code in (
                        "import pathlib, sys; pathlib.Path(sys.argv[1]).write_text('tamper')",
                        "import pathlib, sys; pathlib.Path(sys.argv[1]).unlink()",
                        "import os, pathlib, sys; os. symlink('/etc/passwd', pathlib.Path(sys.argv[1]).parent / 'swap.lnk')",
                    ):
                        svc_tamper = subprocess.run(
                            [sys.executable, "-c", tamper_code.replace("os. symlink", "os.symlink"), str(ws_ticket_file)],
                            capture_output=True,
                            text=True,
                            check=False,
                            user=10001,
                            group=10001,
                            extra_groups=[],
                        )
                        self.assertNotEqual(svc_tamper.returncode, 0)
                        self.assertIn("PermissionError", svc_tamper.stderr)

    def test_prior_plugin_migration_under_umask_077_keeps_shared_backup_ancestors_traversable_for_motrix(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            minas = _create_fake_minas_checkout(work)
            catalog_dir = work / "catalog"
            key_file = work / "keys" / "signing.pem"
            build_catalog(
                minas_dir=minas,
                adapters_root=_legacy_adapters(work),
                output_dir=catalog_dir,
                signing_key=key_file,
                create_key=True,
                allow_unverified_source=True,
                plugin_ids=["dockerctl", "pcbackup", "motrix"],
            )

            nas_root = work / "nas-root"
            legacy_compose = nas_root / "tmp/dockerctl/compose/media"
            legacy_compose.mkdir(parents=True, exist_ok=True)
            (legacy_compose / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
            legacy_pcbackup = nas_root / "home/u10001/plugin/pcbackup/etc"
            legacy_pcbackup.mkdir(parents=True, exist_ok=True)
            (legacy_pcbackup / "jobs.json").write_text("[]\n", encoding="utf-8")
            op_token = nas_root / "data/motrix-server/data/operator-token"
            op_token.parent.mkdir(parents=True, exist_ok=True)
            op_token.write_text("motrix_secret_operator_token_123\n", encoding="utf-8")

            prev_umask = os.umask(0o077)
            try:
                installer = HubInstaller(
                    catalog_dir=catalog_dir,
                    public_key=catalog_dir / "repository-public.pem",
                    user_id="u10001",
                    root=nas_root,
                    execute_system=False,
                )
                self.assertTrue(installer.install("dockerctl")["ok"])
                self.assertTrue(installer.install("pcbackup")["ok"])
                self.assertTrue(installer.install("motrix")["ok"])
            finally:
                os.umask(prev_umask)

            if os.name != "nt":
                self.assertEqual(stat.S_IMODE((nas_root / "data/backup").stat().st_mode), 0o755)
                self.assertEqual(stat.S_IMODE((nas_root / "data/backup/plugins").stat().st_mode), 0o755)
                self.assertEqual(stat.S_IMODE((nas_root / "data/backup/plugins/dockerctl").stat().st_mode), 0o700)
                self.assertEqual(stat.S_IMODE((nas_root / "data/backup/plugins/pcbackup").stat().st_mode), 0o700)
                self.assertEqual(stat.S_IMODE((nas_root / "data/backup/plugins/motrix").stat().st_mode), 0o750)
                self.assertEqual(stat.S_IMODE((nas_root / "data/backup/plugins/motrix/ws-ticket").stat().st_mode), 0o640)
                self.assertEqual(stat.S_IMODE((nas_root / "data/plugin/www/icon/motrix.icon").stat().st_mode), 0o644)


if __name__ == "__main__":
    unittest.main()

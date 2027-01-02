"""Tests for hub.deploy one-click deployment, preflight, trust anchor, repair, uninstall & scripts/deploy.sh."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import mock_open, patch

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from hub import deploy as deploy_mod
from hub import native_entry
from hub.installer import HubError, HubInstaller
from hub.log_utils import HUB_OWN_LOG_SERVICES, persistent_log_filename
from hub.security import LanAuthManager
from hub.signing import sha256_digest
from tests._helpers import build_sample_catalog, snapshot_tree


class HubDeployLifecycleTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp_dir = tempfile.TemporaryDirectory()
        work = Path(cls._tmp_dir.name)
        signing_key = work / "keys" / "v1.pem"
        cls._cat_v1, cls._pub_v1, cls._fp_v1 = build_sample_catalog(
            work / "v1", version="1.0.0", signing_key=signing_key,
        )
        cls._cat_v11, _, _ = build_sample_catalog(work / "v1.1", version="1.1.0", signing_key=signing_key)
        cls._cat_v2_newkey, cls._pub_v2, cls._fp_v2 = build_sample_catalog(work / "v2", version="2.0.0")

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp_dir.cleanup()

    def test_repair_restores_without_upgrading_and_uninstall_boundaries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "nas"
            root.mkdir()
            deploy_mod.deploy_install(
                user_id="u10001",
                catalog_dir=self._cat_v1,
                root=root,
                trusted_public_key=self._pub_v1,
                initial_password_reader=lambda: "Initial test password",
            )
            anchor = root / "data/plugin/plugin-hub/trusted-repository-public.pem"
            inst = HubInstaller(
                catalog_dir=self._cat_v1,
                public_key=anchor,
                user_id="u10001",
                root=root,
                execute_system=False,
            )
            inst.install("demoapp")

            # Simulate deleted nginx config & volatile UI dirs
            (root / "etc/nginx/conf.d/luci/xiaomi-plugin-hub.conf").unlink()
            shutil.rmtree(root / "home/u10001/plugin/demoapp")
            hub_root = root / "data/plugin/plugin-hub"
            (hub_root / "current/hub/VERSION").unlink()  # Original Hub 1.0.0 runtime.

            stale_repair_dir = root / "data/plugin/plugin-hub/.deploy-backup-99999"
            stale_repair_dir.mkdir(parents=True, exist_ok=True)
            (stale_repair_dir / "marker.txt").write_text("stale", encoding="utf-8")

            current = hub_root / "current"
            current.rename(hub_root / "held")
            try:
                with self.assertRaises(deploy_mod.DeployError) as missing_runtime:
                    deploy_mod.deploy_repair(user_id="u10001", root=root, dry_run=True)
                self.assertEqual(missing_runtime.exception.code, "HUB_RUNTIME_MISSING")
                self.assertFalse(current.exists())
            finally:
                (hub_root / "held").rename(current)
            dry_rep = deploy_mod.deploy_repair(user_id="u10001", root=root, dry_run=True)
            self.assertTrue(dry_rep["dryRun"])
            self.assertFalse((root / "etc/nginx/conf.d/luci/xiaomi-plugin-hub.conf").exists())
            self.assertTrue(stale_repair_dir.is_dir())

            with patch.object(deploy_mod.native_entry, "SOURCE", Path(tmp) / "different-checkout"):
                rep = deploy_mod.deploy_repair(user_id="u10001", root=root)
            self.assertTrue(rep["ok"])
            entry = json.loads((hub_root / "native-entry.json").read_text(encoding="utf-8"))
            self.assertEqual(entry["info"]["version"], "1.0.0")
            self.assertFalse(stale_repair_dir.exists())
            self.assertEqual(rep.get("cleanedStaleBackups"), [".deploy-backup-99999"])
            preflight_after = deploy_mod.run_preflight(root, user_id="u10001")
            self.assertFalse(any(c["id"] == "stale_deploy_backup" for c in preflight_after["checks"]))
            self.assertTrue((root / "etc/nginx/conf.d/luci/xiaomi-plugin-hub.conf").is_file())
            malformed_gate = hub_root / "native-projections.json"
            gate_bytes = malformed_gate.read_bytes() if malformed_gate.exists() else None
            malformed_gate.unlink(missing_ok=True)
            malformed_gate.mkdir()
            try:
                for dry in (True, False):
                    with self.assertRaises(deploy_mod.DeployError):
                        deploy_mod.deploy_uninstall(user_id="u10001", root=root, uninstall_plugins=True, dry_run=dry)
                    self.assertIn("demoapp", inst.installed())
            finally:
                malformed_gate.rmdir()
                if gate_bytes is not None:
                    malformed_gate.write_bytes(gate_bytes)

            self.assertTrue((root / "home/u10001/plugin/demoapp/src/ui/index.html").is_file())

            # Uninstall preserves trust anchor, security state, and plugin by default
            sec_file = root / "data/plugin/plugin-hub/security/lan-auth.json"
            sec_file.parent.mkdir(parents=True, exist_ok=True)
            sec_file.write_text("{}", encoding="utf-8")
            un_default = deploy_mod.deploy_uninstall(user_id="u10001", root=root)
            self.assertTrue(un_default["ok"])
            self.assertFalse((root / "etc/nginx/conf.d/luci/xiaomi-plugin-hub.conf").exists())
            self.assertTrue(anchor.is_file())
            self.assertTrue(sec_file.is_file())
            self.assertEqual(inst.installed(), {"demoapp": "1.0.0"})
            self.assertTrue((root / "etc/cron.d/xiaomi-plugin-hub-restore").is_file())
            self.assertTrue((root / "data/plugin/plugin-hub/boot-restore.sh").is_file())
            self.assertTrue((root / "etc/syshotplug/pool/50.xiaomi-plugin-hub").is_file())
            self.assertFalse((root / "etc/syshotplug/pool/50.xiaomi-plugin-hub").is_symlink())

            # Opt-in --uninstall-plugins + --clean-security + --remove-trust-anchor
            un_full = deploy_mod.deploy_uninstall(
                user_id="u10001",
                root=root,
                clean_security=True,
                remove_trust_anchor=True,
                uninstall_plugins=True,
            )
            self.assertEqual(un_full["uninstalledPlugins"], ["demoapp"])
            self.assertFalse((root / "etc/cron.d/xiaomi-plugin-hub-restore").exists())
            self.assertFalse((root / "etc/syshotplug/pool/50.xiaomi-plugin-hub").exists())
            self.assertFalse(anchor.exists())
            self.assertFalse(sec_file.exists())
            self.assertEqual(inst.installed(), {})

    def test_deploy_lock_contention_cli_json_and_shell_wrapper(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "nas"
            root.mkdir()

            with deploy_mod._deploy_lock(root):
                rc = deploy_mod.main(
                    [
                        "install",
                        "--user-id",
                        "u10001",
                        "--catalog",
                        str(self._cat_v1),
                        "--public-key-sha256",
                        self._fp_v1,
                        "--root",
                        str(root),
                        "--json",
                    ]
                )
                self.assertEqual(rc, 2)

            rc_pre = deploy_mod.main(["preflight", "--root", str(root), "--json"])
            self.assertEqual(rc_pre, 0)

            deploy_sh = REPO_ROOT / "scripts/deploy.sh"
            raw_sh = deploy_sh.read_bytes()
            self.assertNotIn(b"\r\n", raw_sh)
            sh_bin = shutil.which("sh")
            if sh_bin:
                chk = subprocess.run([sh_bin, "-n", str(deploy_sh)], capture_output=True, text=True, check=False)
                self.assertEqual(chk.returncode, 0, chk.stderr)
                # Git Bash can find a Windows Store alias even when it has no working python3.
                if os.name != "nt" or subprocess.run([sh_bin, "-c", "python3 --version"], capture_output=True).returncode == 0:
                    proc = subprocess.run(
                        [sh_bin, "scripts/deploy.sh", "install", "--user-id", "u10001", "--catalog", str(self._cat_v1),
                         "--root", str(root), "--trust-catalog-key", "--dry-run", "--json"],
                        cwd=REPO_ROOT,
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    parsed = json.loads(proc.stdout)
                    self.assertTrue(parsed["ok"])
                    self.assertEqual(parsed["trustAnchor"]["sha256"], self._fp_v1)

    def test_symlink_escape_under_root_is_blocked(self) -> None:
        if os.name == "nt":
            # Verify detection also holds via Path.is_symlink guard even without OS symlink privileges
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp) / "nas"
                root.mkdir()
                with patch.object(Path, "is_symlink", autospec=True, side_effect=lambda p: p.name == "plugin"):
                    res = deploy_mod.run_preflight(root)
                self.assertFalse(res["ok"])
            return

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "nas"
            outside = base / "outside"
            outside.mkdir()
            (root / "data").mkdir(parents=True)
            (root / "data/plugin").symlink_to(outside)
            with self.assertRaises(deploy_mod.DeployError) as safe_exc:
                deploy_mod._safe_target(root.resolve(), "/data/plugin/plugin-hub")
            self.assertEqual(safe_exc.exception.code, "UNSAFE_SYMLINK")
            with self.assertRaises(deploy_mod.DeployError) as exc_ctx:
                deploy_mod.deploy_install(
                    user_id="u10001",
                    catalog_dir=self._cat_v1,
                    root=root,
                    public_key_sha256=self._fp_v1,
                )
            self.assertIn(exc_ctx.exception.code, ("PREFLIGHT_FAILED", "UNSAFE_SYMLINK"))
            self.assertIn("Refusing symlink", str(exc_ctx.exception))

    def test_in_lock_reverification_blocks_concurrent_anchor_change_and_catalog_toctou(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            root = work / "nas"
            root.mkdir()
            deploy_mod.deploy_install(
                user_id="u10001",
                catalog_dir=self._cat_v1,
                root=root,
                public_key_sha256=self._fp_v1,
                initial_password_reader=lambda: "Initial test password",
            )

            anchor = root / "data/plugin/plugin-hub/trusted-repository-public.pem"
            orig_lock = deploy_mod._deploy_lock

            @contextlib.contextmanager
            def _rotate_before_lock(r: Path):
                anchor.write_bytes(self._pub_v2.read_bytes())
                with orig_lock(r):
                    yield

            with patch.object(deploy_mod, "_deploy_lock", side_effect=_rotate_before_lock):
                with self.assertRaises(deploy_mod.DeployError) as changed_exc:
                    deploy_mod.deploy_upgrade(
                        user_id="u10001",
                        catalog_dir=self._cat_v2_newkey,
                        root=root,
                        trusted_public_key=self._pub_v2,
                        rotate_trust_anchor=True,
                    )
            self.assertEqual(changed_exc.exception.code, "TRUST_ANCHOR_CHANGED")
            self.assertEqual(changed_exc.exception.exit_code, 2)
            self.assertEqual(anchor.read_bytes(), self._pub_v2.read_bytes())

            # Restore v1 anchor so pre-lock repair sees v1, while concurrent process upgrades catalog+anchor to v2
            anchor.write_bytes(self._pub_v1.read_bytes())
            installed_cat = root / "data/plugin/plugin-hub/catalog"

            @contextlib.contextmanager
            def _concurrent_upgrade_to_v2(r: Path):
                shutil.rmtree(installed_cat)
                shutil.copytree(self._cat_v2_newkey, installed_cat)
                anchor.write_bytes(self._pub_v2.read_bytes())
                with orig_lock(r):
                    yield

            with patch.object(deploy_mod, "_deploy_lock", side_effect=_concurrent_upgrade_to_v2):
                with self.assertRaises(deploy_mod.DeployError) as repair_exc:
                    deploy_mod.deploy_repair(user_id="u10001", root=root)
            self.assertEqual(repair_exc.exception.code, "TRUST_ANCHOR_CHANGED")
            self.assertEqual(repair_exc.exception.exit_code, 2)

            tamper_root = work / "nas-tamper"
            tamper_root.mkdir()
            cat_copy = work / "cat-toctou"
            shutil.copytree(self._cat_v1, cat_copy)

            @contextlib.contextmanager
            def _tamper_before_lock(r: Path):
                (cat_copy / "evil.txt").write_text("late-tamper", encoding="utf-8")
                with orig_lock(r):
                    yield

            with patch.object(deploy_mod, "_deploy_lock", side_effect=_tamper_before_lock):
                with self.assertRaises(deploy_mod.DeployError) as tamper_exc:
                    deploy_mod.deploy_install(
                        user_id="u10001",
                        catalog_dir=cat_copy,
                        root=tamper_root,
                        public_key_sha256=self._fp_v1,
                    )
            self.assertEqual(tamper_exc.exception.code, "CATALOG_VERIFICATION_FAILED")
            self.assertFalse((tamper_root / "data/plugin/plugin-hub/native-entry.json").exists())
            self.assertFalse((tamper_root / "data/plugin/plugin-hub/trusted-repository-public.pem").exists())

    def test_trust_anchor_path_matches_public_key_constant(self) -> None:
        self.assertEqual(deploy_mod.TRUST_ANCHOR_PATH, deploy_mod.TRUSTED_PUBLIC_KEY_POSIX)
        self.assertEqual(deploy_mod.TRUST_ANCHOR_PATH, f"{deploy_mod.HUB_BASE_POSIX}/trusted-repository-public.pem")

    def test_deploy_install_and_rollback_restore_pool_hotplug_hook(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "nas"
            root.mkdir()
            deploy_mod.deploy_install(
                user_id="u10001",
                catalog_dir=self._cat_v1,
                root=root,
                trusted_public_key=self._pub_v1,
                initial_password_reader=lambda: "Initial test password",
            )
            hotplug = root / "etc/syshotplug/pool/50.xiaomi-plugin-hub"
            self.assertTrue(hotplug.is_file())
            self.assertFalse(hotplug.is_symlink())
            hotplug.write_text("#!/bin/sh\n# custom-v1\n", encoding="utf-8")

            with patch.object(
                deploy_mod.native_entry,
                "install",
                side_effect=RuntimeError("boom after hook"),
            ):
                with self.assertRaises(deploy_mod.DeployError):
                    deploy_mod.deploy_upgrade(
                        user_id="u10001",
                        catalog_dir=self._cat_v11,
                        root=root,
                    )
            self.assertEqual(hotplug.read_text(encoding="utf-8"), "#!/bin/sh\n# custom-v1\n")

            # Simulated repair cleanly refreshes the hook file back to shipped contents.
            rep = deploy_mod.deploy_repair(user_id="u10001", root=root)
            self.assertTrue(rep["ok"])
            self.assertIn("--pool-mounted", hotplug.read_text(encoding="utf-8"))

    def test_deploy_withdraw_does_not_recreate_buffered_logs_at_shutdown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "nas"
            root.mkdir()
            code = """
import logging
from pathlib import Path
import sys
from hub import deploy
root = Path(sys.argv[1])
deploy.deploy_uninstall(user_id="u10001", root=root, execute_system=False)
logging.shutdown()
"""
            completed = subprocess.run([sys.executable, "-B", "-c", code, str(root)],
                                       cwd=REPO_ROOT, capture_output=True, text=True, timeout=20)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertIn("event=hub_uninstall_started", completed.stderr)
            self.assertIn("event=hub_uninstall_succeeded", completed.stderr)
            self.assertFalse((root / "data/plugin/plugin-hub/logs/hub-deploy.log").exists())

            failed_root = Path(tmp) / "failed"
            failed_root.mkdir()
            code = """
import logging
from pathlib import Path
import sys
from unittest.mock import patch
from hub import deploy
root = Path(sys.argv[1])
with patch.object(deploy.native_entry, "withdraw", side_effect=RuntimeError("synthetic failure")):
    try:
        deploy.deploy_uninstall(user_id="u10001", root=root, execute_system=False)
    except deploy.DeployError:
        pass
    else:
        raise AssertionError("expected withdrawal failure")
logging.shutdown()
"""
            failed = subprocess.run([sys.executable, "-B", "-c", code, str(failed_root)],
                                    cwd=REPO_ROOT, capture_output=True, text=True, timeout=20)
            self.assertEqual(failed.returncode, 0, failed.stderr)
            text = (failed_root / "data/plugin/plugin-hub/logs/hub-deploy.log").read_text()
            self.assertIn("event=hub_uninstall_started", text)
            self.assertIn("event=hub_uninstall_failed", text)

    def test_withdraw_cleans_persistent_logs_by_plugin_presence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "nas"
            root.mkdir()
            deploy_mod.deploy_install(
                user_id="u10001",
                catalog_dir=self._cat_v1,
                root=root,
                public_key_sha256=self._fp_v1,
                initial_password_reader=lambda: "Initial test password",
            )
            hub_base = root / "data/plugin/plugin-hub"
            logs_dir = hub_base / "logs"
            logs_dir.mkdir(parents=True, exist_ok=True)
            state_dir = hub_base / "state"
            state_dir.mkdir(parents=True, exist_ok=True)

            # Case 1: Managed plugin still exists -> remove only HUB_OWN_LOG_SERVICES, preserve dockerctl.log
            (state_dir / "dockerctl.json").write_text('{"managed": true}', encoding="utf-8")
            for svc in (*HUB_OWN_LOG_SERVICES, "dockerctl"):
                fname = persistent_log_filename(svc)
                assert fname is not None
                (logs_dir / fname).write_text("log\n", encoding="utf-8")
                (logs_dir / f"{fname}.1").write_text("log1\n", encoding="utf-8")

            native_entry.withdraw(root)
            for svc in HUB_OWN_LOG_SERVICES:
                fname = persistent_log_filename(svc)
                assert fname is not None
                self.assertFalse((logs_dir / fname).exists())
                self.assertFalse((logs_dir / f"{fname}.1").exists())
            self.assertTrue((logs_dir / "dockerctl.log").is_file())

            # Case 2: No managed plugins remain -> remove all allowlisted logs and empty logs/ directory
            (state_dir / "dockerctl.json").unlink()
            (logs_dir / "hub.log").write_text("hub\n", encoding="utf-8")
            native_entry.withdraw(root)
            self.assertFalse(logs_dir.exists())

    def test_read_install_password_retries_weak_and_mismatched_inputs(self) -> None:
        prompts = iter([
            "short",
            "valid-pass-1234",
            "mismatch-pass-12",
            "final-valid-pass-123",
            "final-valid-pass-123",
        ])
        stderr_buf = io.StringIO()
        with patch("hub.deploy.getpass.getpass", side_effect=lambda _p="": next(prompts)), \
                contextlib.redirect_stderr(stderr_buf):
            pw = deploy_mod._read_install_password(from_stdin=False, max_attempts=5)
        self.assertEqual(pw, "final-valid-pass-123")
        self.assertIn("密码长度不足 12 个字符", stderr_buf.getvalue())
        self.assertIn("两次输入的管理密码不一致", stderr_buf.getvalue())

        with patch("hub.deploy.getpass.getpass", side_effect=lambda _p="": "short"), \
                contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(deploy_mod.DeployError) as exc:
                deploy_mod._read_install_password(from_stdin=False, max_attempts=2)
            self.assertEqual(exc.exception.code, "WEAK_PASSWORD")

        invalid = UnicodeDecodeError("utf-8", b"\xb2", 0, 1, "invalid start byte")
        escaped = b"\xb2\xe2".decode("utf-8", errors="surrogateescape")
        for bad_input in (invalid, escaped):
            with (self.subTest(value=type(bad_input).__name__),
                  patch("hub.deploy.getpass.getpass", side_effect=["valid-pass-1234", bad_input]),
                  patch("hub.deploy.open", side_effect=OSError("no controlling terminal")),
                  contextlib.redirect_stderr(io.StringIO()) as stderr,
                  self.assertRaisesRegex(deploy_mod.DeployError, "UTF-8") as exc):
                deploy_mod._read_install_password(from_stdin=False)
            self.assertEqual(exc.exception.code, "LAN_PASSWORD_REQUIRED")
            self.assertEqual(stderr.getvalue(), "\n" if bad_input is invalid else "")

        if os.name == "posix":
            with (patch("hub.deploy.getpass.getpass", side_effect=invalid),
                  patch("hub.deploy.open", mock_open()) as open_tty,
                  contextlib.redirect_stderr(io.StringIO()) as log,
                  self.assertRaisesRegex(deploy_mod.DeployError, "UTF-8")):
                open_tty.return_value.isatty.return_value = True
                deploy_mod._read_install_password(from_stdin=False)
            open_tty.return_value.write.assert_called_once_with(b"\n")
            self.assertEqual(log.getvalue(), "")

    def test_cli_auto_detects_user_id_default_catalog_and_cert_summary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            root = work / "nas"
            (root / "data/plugin").mkdir(parents=True)

            # Missing u*.list in non-interactive mode fails with USER_ID_REQUIRED
            with contextlib.redirect_stderr(io.StringIO()):
                rc_missing = deploy_mod.main(["repair", "--root", str(root), "--json"])
            self.assertNotEqual(rc_missing, 0)

            (root / "data/plugin/u10001.list").write_text("{}", encoding="utf-8")
            (root / "data/plugin/u10002.list").write_text("{}", encoding="utf-8")

            # Multiple users in non-interactive mode fails with AMBIGUOUS_USER_ID
            ambig_out = io.StringIO()
            with contextlib.redirect_stdout(ambig_out):
                rc_ambig = deploy_mod.main(["install", "--root", str(root), "--catalog", str(self._cat_v1), "--json"])
            self.assertNotEqual(rc_ambig, 0)
            self.assertEqual(json.loads(ambig_out.getvalue())["errorCode"], "AMBIGUOUS_USER_ID")

            # Interactive selection chooses user 2 cleanly
            fake_stdin = io.StringIO("2\n")
            with patch.object(sys, "stdin", fake_stdin), \
                    patch.object(fake_stdin, "isatty", return_value=True), \
                    contextlib.redirect_stdout(io.StringIO()):
                selected = deploy_mod._resolve_cli_user_id(root, None, interactive=True, as_json=False)
            self.assertEqual(selected, "u10002")

            # Single user + omitted --catalog inside unpacked deploy dir succeeds and prints cert summary
            (root / "data/plugin/u10002.list").unlink()
            unpacked = work / "unpacked"
            unpacked.mkdir()
            shutil.copytree(self._cat_v1, unpacked / "catalog")
            cert_path = root / "data/plugin/plugin-hub/tls/lan-cert.pem"
            cert_path.parent.mkdir(parents=True)
            subprocess.run(
                [
                    deploy_mod.find_openssl(), "req", "-x509", "-newkey", "ec",
                    "-pkeyopt", "ec_paramgen_curve:prime256v1",
                    "-keyout", str(work / "lan-key.pem"), "-out", str(cert_path),
                    "-days", "1", "-nodes", "-subj", "/CN=127.0.0.1",
                ],
                check=True,
                capture_output=True,
            )

            # Missing catalog/ beside SOURCE raises CATALOG_REQUIRED
            with self.assertRaises(deploy_mod.DeployError) as cat_exc:
                with patch.object(deploy_mod.native_entry, "SOURCE", work / "no-catalog"):
                    deploy_mod._resolve_cli_catalog(None)
            self.assertEqual(cat_exc.exception.code, "CATALOG_REQUIRED")

            human_out = io.StringIO()
            with patch.object(deploy_mod.native_entry, "SOURCE", unpacked), \
                    patch.object(deploy_mod, "EMBEDDED_OFFICIAL_PUBLIC_KEY_SHA256", self._fp_v1), \
                    patch.object(deploy_mod.native_entry, "install", return_value=None), \
                    patch.object(sys, "stdin", io.StringIO("auto-detected-password-123\n")), \
                    contextlib.redirect_stdout(human_out):
                rc_ok = deploy_mod.main(["install", "--root", str(root), "--lan-password-stdin"])
            self.assertEqual(rc_ok, 0)
            out_text = human_out.getvalue()
            self.assertIn("已自动识别机主账号：u10001", out_text)
            self.assertIn("局域网管理面板：", out_text)
            self.assertIn("本机 HTTPS 证书 SHA-256 指纹：", out_text)

    def test_system_tool_resolution_preflight_and_repair_without_sbin_in_path(self) -> None:
        with patch.object(deploy_mod.os, "name", "posix"), \
                patch.object(deploy_mod.shutil, "which", return_value=None), \
                patch.object(deploy_mod.Path, "is_file", autospec=True, side_effect=lambda p: str(p).replace("\\", "/") == "/usr/sbin/nginx"), \
                patch.object(deploy_mod.os, "access", return_value=True):
            self.assertEqual(deploy_mod.find_nginx(), "/usr/sbin/nginx")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "nas"
            root.mkdir()
            with patch.object(deploy_mod, "_validate_root", return_value=(root.resolve(), False)), \
                    patch.object(deploy_mod.os, "geteuid", return_value=0, create=True), \
                    patch.object(deploy_mod.shutil, "which", return_value=None), \
                    patch.object(deploy_mod, "find_systemctl", return_value="/usr/bin/systemctl"), \
                    patch.object(deploy_mod, "find_nginx", return_value="/usr/sbin/nginx"):
                res = deploy_mod.run_preflight(root, user_id="u10001")
            tools_check = next(c for c in res["checks"] if c["id"] == "system_tools")
            self.assertEqual(tools_check["status"], "pass")
            self.assertEqual(tools_check["summary"], "systemctl and nginx available")

        with patch.object(deploy_mod.subprocess, "run", side_effect=FileNotFoundError(2, "No such file or directory", "nginx")):
            with self.assertRaises(deploy_mod.DeployError) as exc_ctx:
                deploy_mod._run_sys(["nginx", "-t"], check_label="nginx -t")
        self.assertEqual(exc_ctx.exception.code, "SYSTEM_COMMAND_FAILED")
        self.assertIn("nginx -t failed:", str(exc_ctx.exception))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "nas"
            root.mkdir()
            deploy_mod.deploy_install(
                user_id="u10001",
                catalog_dir=self._cat_v1,
                root=root,
                public_key_sha256=self._fp_v1,
                initial_password_reader=lambda: "Initial test password",
            )
            recorded_cmds: list[list[str]] = []
            with patch.object(deploy_mod, "_validate_root", return_value=(root.resolve(), False)), \
                    patch.object(deploy_mod.os, "geteuid", return_value=0, create=True), \
                    patch.object(deploy_mod, "_verify_anchor_permissions", return_value=None), \
                    patch.object(deploy_mod, "find_systemctl", return_value="/bin/systemctl"), \
                    patch.object(deploy_mod, "find_nginx", return_value="/usr/sbin/nginx"), \
                    patch.object(deploy_mod.native_entry, "install", return_value=None), \
                    patch.object(deploy_mod.HubInstaller, "restore_managed", return_value={"ok": True, "restored": [], "failed": []}), \
                    patch.object(deploy_mod, "_run_sys", side_effect=lambda cmd, *, check_label: recorded_cmds.append(list(cmd))), \
                    patch.object(deploy_mod, "_probe_hub_health", return_value=None):
                rep_res = deploy_mod.deploy_repair(user_id="u10001", root=root, execute_system=True)
            self.assertTrue(rep_res["ok"])
            self.assertIn(["/usr/sbin/nginx", "-t"], recorded_cmds)
            self.assertIn(["/bin/systemctl", "daemon-reload"], recorded_cmds)
            self.assertIn(["/bin/systemctl", "reload", "nginx"], recorded_cmds)


if __name__ == "__main__":
    unittest.main()

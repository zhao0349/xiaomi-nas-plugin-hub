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

from hub import deploy as deploy_mod, fs_primitives, native_entry, native_paths
from hub.fs_primitives import HubError
from hub.installer import HubInstaller
from hub.log_utils import HUB_OWN_LOG_SERVICES, persistent_log_filename
from hub.security import LanAuthManager
from hub.signing import sha256_digest
from tests._helpers import build_sample_catalog, snapshot_tree


class HubDeployTest(unittest.TestCase):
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

    def test_catalog_publish_failure_restores_previous_public_index(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, dest = root / "source", root / "catalog"
            source.mkdir()
            dest.mkdir()
            (source / "catalog.json").write_text("new", encoding="utf-8")
            (dest / "catalog.json").write_text("old", encoding="utf-8")
            (dest / "old-icon").write_text("old icon", encoding="utf-8")

            real_replace = os.replace

            def fail_publish(src, dst):
                if Path(dst) == dest and (Path(src) / "catalog.json").read_text(encoding="utf-8") == "new":
                    raise OSError("injected catalog publish failure")
                return real_replace(src, dst)

            with patch.object(deploy_mod.os, "replace", side_effect=fail_publish):
                with self.assertRaisesRegex(OSError, "injected catalog publish failure"):
                    deploy_mod._sync_clean_catalog_dir(source, dest)
            self.assertEqual((dest / "catalog.json").read_text(encoding="utf-8"), "old")
            self.assertTrue((dest / "old-icon").is_file())
            self.assertFalse(list(root.glob(".catalog.stage-*")))

            deploy_mod._sync_clean_catalog_dir(source, dest)
            self.assertEqual((dest / "catalog.json").read_text(encoding="utf-8"), "new")
            self.assertFalse((dest / "old-icon").exists())
            self.assertFalse(list(root.glob(".catalog.stage-*")))

    def test_preflight_is_read_only_and_reports_checks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "nas"
            root.mkdir()
            before = snapshot_tree(root)
            res = deploy_mod.run_preflight(root, user_id="u10001")
            after = snapshot_tree(root)
            self.assertEqual(before, after)
            self.assertTrue(res["ok"])
            self.assertTrue(res["isolatedRoot"])
            check_ids = {c["id"] for c in res["checks"]}
            self.assertTrue({"user_id", "root_privilege", "python_version", "openssl", "disk_space", "system_paths", "trust_anchor"} <= check_ids)

            bad = deploy_mod.run_preflight(root, user_id="../evil")
            self.assertFalse(bad["ok"])

            stale_dir = root / "data/plugin/plugin-hub/.deploy-backup-99999"
            stale_dir.mkdir(parents=True)
            before_stale = snapshot_tree(root)
            res_stale = deploy_mod.run_preflight(root, user_id="u10001")
            self.assertEqual(before_stale, snapshot_tree(root))
            self.assertTrue(res_stale["ok"])
            self.assertGreaterEqual(res_stale["summary"]["warn"], 1)
            stale_check = next(c for c in res_stale["checks"] if c["id"] == "stale_deploy_backup")
            self.assertEqual(stale_check["status"], "warn")
            self.assertEqual(stale_check["paths"], [".deploy-backup-99999"])
            self.assertIn("if no deployment is currently running", stale_check["summary"])
            self.assertIn("deploy.sh repair", stale_check["summary"])

    def test_bootstrap_requires_trust_source_and_rejects_tampering(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.object(fs_primitives, "EMBEDDED_OFFICIAL_PUBLIC_KEY_SHA256", None):
            work = Path(tmp)
            root = work / "nas"
            root.mkdir()

            with self.assertRaises(deploy_mod.DeployError) as no_src:
                deploy_mod.deploy_install(user_id="u10001", catalog_dir=self._cat_v1, root=root)
            self.assertEqual(no_src.exception.code, "TRUST_SOURCE_REQUIRED")

            with self.assertRaises(deploy_mod.DeployError) as catalog_key:
                deploy_mod.deploy_install(user_id="u10001", catalog_dir=self._cat_v1, root=root,
                                          trusted_public_key=self._cat_v1 / "repository-public.pem")
            self.assertEqual(catalog_key.exception.code, "TRUST_SOURCE_REQUIRED")

            with self.assertRaises(deploy_mod.DeployError) as bad_fp:
                deploy_mod.deploy_install(
                    user_id="u10001",
                    catalog_dir=self._cat_v1,
                    root=root,
                    public_key_sha256="0" * 64,
                )
            self.assertEqual(bad_fp.exception.code, "TRUST_ANCHOR_FINGERPRINT_MISMATCH")

            with self.assertRaises(deploy_mod.DeployError) as mismatch_pair:
                deploy_mod.deploy_install(
                    user_id="u10001",
                    catalog_dir=self._cat_v1,
                    root=root,
                    trusted_public_key=self._pub_v1,
                    public_key_sha256=self._fp_v2,
                )
            self.assertEqual(mismatch_pair.exception.code, "TRUST_ANCHOR_FINGERPRINT_MISMATCH")

            for explicit in ({"trusted_public_key": self._pub_v1}, {"public_key_sha256": self._fp_v1}):
                with self.subTest(explicit=explicit), self.assertRaises(deploy_mod.DeployError) as conflict:
                    deploy_mod.deploy_install(
                        user_id="u10001", catalog_dir=self._cat_v1, root=root, trust_catalog_key=True, **explicit,
                    )
                self.assertEqual(conflict.exception.code, "CONFLICTING_TRUST_OPTIONS")

            # Tamper catalog SHA256SUMS.txt or undeclared file must fail before writing root
            tampered = work / "tampered-cat"
            shutil.copytree(self._cat_v1, tampered)
            (tampered / "evil.txt").write_text("oops", encoding="utf-8")
            with self.assertRaises(deploy_mod.DeployError) as undecl:
                deploy_mod.deploy_install(
                    user_id="u10001",
                    catalog_dir=tampered,
                    root=root,
                    public_key_sha256=self._fp_v1,
                )
            self.assertEqual(undecl.exception.code, "CATALOG_VERIFICATION_FAILED")
            self.assertEqual(snapshot_tree(root), {})

    def test_embedded_fingerprint_authenticates_first_install(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            fs_primitives, "EMBEDDED_OFFICIAL_PUBLIC_KEY_SHA256", self._fp_v1,
        ):
            root = Path(tmp)
            with self.assertRaises(deploy_mod.DeployError) as mismatch:
                deploy_mod.deploy_install(user_id="u10001", catalog_dir=self._cat_v2_newkey, root=root)
            self.assertEqual(mismatch.exception.code, "TRUST_ANCHOR_FINGERPRINT_MISMATCH")
            self.assertEqual(snapshot_tree(root), {})

            installed = deploy_mod.deploy_install(
                user_id="u10001", catalog_dir=self._cat_v1, root=root,
                initial_password_reader=lambda: "Initial test password",
            )
            self.assertEqual(installed["trustAnchor"]["action"], "pinned")
            anchor = root / fs_primitives.TRUSTED_PUBLIC_KEY_POSIX.lstrip("/")
            self.assertEqual(anchor.read_bytes(), self._pub_v1.read_bytes())

    def test_self_built_catalog_key_pinning_reuse_and_rotation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "nas"
            root.mkdir()
            installed = deploy_mod.deploy_install(
                user_id="u10001", catalog_dir=self._cat_v2_newkey, root=root, trust_catalog_key=True,
                initial_password_reader=lambda: "Initial test password",
            )
            self.assertEqual(installed["trustAnchor"]["action"], "pinned")
            anchor = root / fs_primitives.TRUSTED_PUBLIC_KEY_POSIX.lstrip("/")
            self.assertEqual(anchor.read_bytes(), self._pub_v2.read_bytes())
            repeated = deploy_mod.deploy_install(
                user_id="u10001", catalog_dir=self._cat_v2_newkey, root=root, trust_catalog_key=True,
            )
            self.assertEqual(repeated["trustAnchor"]["action"], "reused")

            with patch.object(fs_primitives, "EMBEDDED_OFFICIAL_PUBLIC_KEY_SHA256", self._fp_v1):
                upgrade = deploy_mod.deploy_upgrade(user_id="u10001", catalog_dir=self._cat_v2_newkey, root=root)
                self.assertEqual(upgrade["trustAnchor"]["action"], "reused")
                self.assertEqual(upgrade["trustAnchor"]["sha256"], self._fp_v2)

            with self.assertRaises(deploy_mod.DeployError) as changed:
                deploy_mod.deploy_install(user_id="u10001", catalog_dir=self._cat_v1, root=root, trust_catalog_key=True)
            self.assertEqual(changed.exception.code, "TRUST_ANCHOR_MISMATCH")

            tampered = Path(tmp) / "tampered"
            shutil.copytree(self._cat_v1, tampered)
            signature = tampered / "catalog.json.sig"
            checksums = tampered / "SHA256SUMS.txt"
            old_digest = sha256_digest(signature)
            shutil.copyfile(self._cat_v2_newkey / signature.name, signature)
            sums = checksums.read_text(encoding="ascii").replace(old_digest, sha256_digest(signature))
            checksums.write_text(sums, encoding="ascii")
            with self.assertRaises(deploy_mod.DeployError) as bad_signature:
                deploy_mod.deploy_upgrade(
                    user_id="u10001", catalog_dir=tampered, root=root, trust_catalog_key=True, rotate_trust_anchor=True,
                )
            self.assertEqual(bad_signature.exception.code, "CATALOG_VERIFICATION_FAILED")
            self.assertEqual(anchor.read_bytes(), self._pub_v2.read_bytes())

            legacy = HubInstaller(self._cat_v2_newkey, anchor, "u10001", root, execute_system=False)
            with patch.object(fs_primitives, "EMBEDDED_OFFICIAL_PUBLIC_KEY_SHA256", self._fp_v1):
                legacy.install("demoapp")  # Explicitly trusted market, distinct from the original author.
                info = legacy.plugin_info("demoapp")
                self.assertEqual((info["signatureStatus"], info["marketPackageAvailable"]), ("thirdParty", True))
            state_file = legacy.state_dir / "demoapp.json"
            state = json.loads(state_file.read_bytes())
            del state["signerFingerprint"], state["signatureStatus"]
            state_file.write_text(json.dumps(state), encoding="utf-8")
            anchor.write_bytes(b"invalid key")
            offline = legacy.plugin_info("demoapp", verified_catalog={"schemaVersion": 1, "packages": []})
            self.assertEqual((offline["signatureStatus"], offline["signatureVerified"], offline["marketPackageAvailable"]),
                             (None, False, False))
            anchor.write_bytes(self._pub_v2.read_bytes())
            rotated = deploy_mod.deploy_upgrade(
                user_id="u10001", catalog_dir=self._cat_v1, root=root, trust_catalog_key=True, rotate_trust_anchor=True,
            )
            self.assertEqual(rotated["trustAnchor"]["action"], "rotated")
            self.assertEqual(rotated["trustAnchor"]["previousSha256"], self._fp_v2)
            self.assertEqual(anchor.read_bytes(), self._pub_v1.read_bytes())
            self.assertEqual(json.loads(state_file.read_bytes())["signerFingerprint"], self._fp_v2)
            market = HubInstaller(self._cat_v1, anchor, "u10001", root, execute_system=False)
            info = market.plugin_info("demoapp")
            self.assertEqual((info["signatureStatus"], info["marketPackageAvailable"]), ("official", False))
            with patch.object(fs_primitives, "EMBEDDED_OFFICIAL_PUBLIC_KEY_SHA256", self._fp_v1):
                self.assertEqual(market.plugin_info("demoapp")["signatureStatus"], "thirdParty")
            with self.assertRaises(HubError) as mismatch:
                market.install("demoapp")
            self.assertEqual(mismatch.exception.code, "PLUGIN_SIGNER_MISMATCH")
            market.uninstall("demoapp")
            market.install("demoapp")
            self.assertEqual(market.plugin_info("demoapp")["signatureStatus"], "thirdParty")

    def test_install_dry_run_idempotency_and_isolated_root_no_host_exec(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "nas"
            root.mkdir()
            real_sub_run = subprocess.run
            observed_cmds: list[list[str]] = []

            def _guarded_run(cmd, *args, **kwargs):
                observed_cmds.append([str(c) for c in cmd])
                if any("systemctl" in str(c) or "nginx" in str(c) for c in cmd):
                    raise AssertionError(f"Host system command must not run in isolated root: {cmd}")
                return real_sub_run(cmd, *args, **kwargs)

            with patch("hub.deploy.subprocess.run", side_effect=_guarded_run):
                def unexpected_prompt() -> str:
                    self.fail("Dry-run and repeat installation must not ask for a password")

                password = "  owner-installed-password  "
                dry = deploy_mod.deploy_install(
                    user_id="u10001",
                    catalog_dir=self._cat_v1,
                    root=root,
                    execute_system=True,  # Must be forced False because root != /
                    public_key_sha256=self._fp_v1,
                    dry_run=True,
                    initial_password_reader=unexpected_prompt,
                )
                self.assertTrue(dry["ok"])
                self.assertTrue(dry["dryRun"])
                self.assertFalse(dry["executeSystem"])
                self.assertEqual(snapshot_tree(root), {})

                with self.assertRaises(deploy_mod.DeployError) as missing_password:
                    deploy_mod.deploy_install(
                        user_id="u10001", catalog_dir=self._cat_v1, root=root, public_key_sha256=self._fp_v1,
                    )
                self.assertEqual(missing_password.exception.code, "LAN_PASSWORD_REQUIRED")
                hub_base = root / deploy_mod.HUB_BASE_POSIX.lstrip("/")
                self.assertFalse((hub_base / "current").exists())
                legacy_credential = hub_base / "admin-token"
                hub_base.mkdir(parents=True, exist_ok=True)
                legacy_credential.write_text("retired-bootstrap-secret", encoding="ascii")
                res1 = deploy_mod.deploy_install(
                    user_id="u10001",
                    catalog_dir=self._cat_v1,
                    root=root,
                    execute_system=True,
                    public_key_sha256=self._fp_v1,
                    initial_password_reader=lambda: password,
                )
                self.assertTrue(res1["ok"])
                self.assertEqual(res1["trustAnchor"]["action"], "pinned")
                self.assertFalse(res1["executeSystem"])
                auth_file = hub_base / "security/lan-auth.json"
                self.assertFalse(legacy_credential.exists())
                auth = LanAuthManager(auth_file)
                self.assertTrue(auth.authenticate_login(password)[0])
                self.assertFalse(auth.authenticate_login("retired-bootstrap-secret")[0])
                original_auth = auth_file.read_bytes()

                # Subsequent install reuses pinned anchor automatically & is idempotent
                with patch.object(native_paths, "SOURCE", root / deploy_mod.CURRENT_POSIX.lstrip("/")):
                    res2 = deploy_mod.deploy_install(
                        user_id="u10001",
                        catalog_dir=self._cat_v1,
                        root=root,
                        initial_password_reader=unexpected_prompt,
                    )
                self.assertEqual(res2["trustAnchor"]["action"], "reused")
                self.assertEqual(auth_file.read_bytes(), original_auth)
            self.assertFalse(any("systemctl" in " ".join(c) or "nginx" in " ".join(c) for c in observed_cmds))

            anchor = root / "data/plugin/plugin-hub/trusted-repository-public.pem"
            self.assertTrue(anchor.is_file())
            deployed_sh = root / "data/plugin/plugin-hub/current/scripts/deploy.sh"
            self.assertTrue(deployed_sh.is_file())
            self.assertNotIn(b"\r\n", deployed_sh.read_bytes())

    def test_upgrade_rollback_stops_hub_and_validates_before_nginx_reload(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            deploy_mod.deploy_install(user_id="u10001", catalog_dir=self._cat_v1, root=root,
                                      public_key_sha256=self._fp_v1,
                                      initial_password_reader=lambda: "Initial test password")
            calls = []
            fail_health = deploy_mod.DeployError("HEALTH_FAILED", "simulated")
            with (patch.object(deploy_mod, "_validate_root", return_value=(root.resolve(), False)),
                  patch.object(deploy_mod, "_run_preflight_or_raise", return_value={"checks": [], "ok": True, "summary": {}}),
                  patch.object(deploy_mod, "_verify_anchor_permissions"),
                  patch.object(deploy_mod, "find_systemctl", return_value="test-systemctl"),
                  patch.object(deploy_mod, "find_nginx", return_value="test-nginx"),
                  patch.object(deploy_mod, "_hub_was_active", return_value=True),
                  patch.object(deploy_mod, "_run_sys", side_effect=lambda argv, **_: calls.append(argv)),
                  patch.object(deploy_mod, "_probe_hub_health", side_effect=fail_health)):
                with self.assertRaises(deploy_mod.DeployError):
                    deploy_mod.deploy_upgrade(user_id="u10001", catalog_dir=self._cat_v11, root=root)
            rollback = calls[calls.index(["test-systemctl", "stop", "xiaomi-plugin-hub.service"]):]
            self.assertEqual(rollback, [
                ["test-systemctl", "stop", "xiaomi-plugin-hub.service"], ["test-systemctl", "daemon-reload"],
                ["test-nginx", "-t"], ["test-systemctl", "reload", "nginx"],
                ["test-systemctl", "restart", "xiaomi-plugin-hub.service"],
            ])

    def test_persistent_nginx_failure_does_not_take_down_previous_hub(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            deploy_mod.deploy_install(user_id="u10001", catalog_dir=self._cat_v1, root=root,
                                      public_key_sha256=self._fp_v1,
                                      initial_password_reader=lambda: "Initial test password")
            for after_switch, active in ((False, True), (True, True), (True, False)):
                with self.subTest(after_switch=after_switch, active=active):
                    calls = []
                    def run(argv, *, check_label):
                        calls.append(argv)
                        if argv == ["nginx-test", "-t"] and (not after_switch or check_label.startswith("rollback")):
                            raise deploy_mod.DeployError("SYSTEM_COMMAND_FAILED", "invalid unrelated nginx config")
                    with (patch.object(deploy_mod, "_validate_root", return_value=(root.resolve(), False)),
                          patch.object(deploy_mod, "_run_preflight_or_raise", return_value={"summary": {}}),
                          patch.object(deploy_mod, "_verify_anchor_permissions"),
                          patch.object(deploy_mod, "find_systemctl", return_value="test-ctl"),
                          patch.object(deploy_mod, "find_nginx", return_value="nginx-test"),
                          patch.object(deploy_mod, "_hub_was_active", return_value=active),
                          patch.object(deploy_mod, "_run_sys", side_effect=run),
                          patch.object(deploy_mod, "_probe_hub_health", side_effect=deploy_mod.DeployError("HEALTH_FAILED", "fixture"))):
                        with self.assertRaises(deploy_mod.DeployError) as caught:
                            deploy_mod.deploy_upgrade(user_id="u10001", catalog_dir=self._cat_v11, root=root)
                    self.assertEqual(caught.exception.code, "ROLLBACK_INCOMPLETE")
                    self.assertTrue(Path(caught.exception.details["backupPath"]).is_dir())
                    self.assertEqual(calls.count(["nginx-test", "-t"]), 2)
                    self.assertEqual(calls.count(["test-ctl", "reload", "nginx"]), int(after_switch))
                    self.assertEqual(calls.count(["test-ctl", "stop", "xiaomi-plugin-hub.service"]), int(after_switch))
                    self.assertEqual(calls.count(["test-ctl", "restart", "xiaomi-plugin-hub.service"]),
                                     int(after_switch) + int(after_switch and active))

    def test_upgrade_anchor_reuse_explicit_rotation_and_atomic_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "nas"
            root.mkdir()

            with self.assertRaises(deploy_mod.DeployError) as missing_hub:
                deploy_mod.deploy_upgrade(
                    user_id="u10001",
                    catalog_dir=self._cat_v11,
                    root=root,
                    trusted_public_key=self._pub_v1,
                )
            self.assertEqual(missing_hub.exception.code, "HUB_NOT_INSTALLED")

            deploy_mod.deploy_install(
                user_id="u10001",
                catalog_dir=self._cat_v1,
                root=root,
                trusted_public_key=self._pub_v1,
                initial_password_reader=lambda: "Initial test password",
            )
            # Install managed plugin + secret + pool0 user file to verify preservation across upgrade
            anchor = root / "data/plugin/plugin-hub/trusted-repository-public.pem"
            inst = HubInstaller(
                catalog_dir=self._cat_v1,
                public_key=anchor,
                user_id="u10001",
                root=root,
                execute_system=False,
            )
            inst.install("demoapp")
            self.assertTrue((root / "data/plugin/plugin-hub/current/scripts/deploy.sh").is_file())
            self.assertFalse((root / "data/plugin/plugin-hub/current/hub/services").exists())
            self.assertFalse((root / "data/plugin/plugin-hub/catalog/bundles").exists())
            # An upgrade must also evict the package cache left by an earlier Hub.
            shutil.copytree(self._cat_v1 / "bundles", root / "data/plugin/plugin-hub/catalog/bundles")
            user_data = root / "nas/pool0/u10001/data/keep.txt"
            user_data.parent.mkdir(parents=True, exist_ok=True)
            user_data.write_text("important", encoding="utf-8")

            # Upgrade with same signing key (no key flag required)
            up1 = deploy_mod.deploy_upgrade(
                user_id="u10001",
                catalog_dir=self._cat_v11,
                root=root,
            )
            self.assertEqual(up1["trustAnchor"]["action"], "reused")
            self.assertEqual(up1["trustAnchor"]["sha256"], self._fp_v1)
            self.assertFalse((root / "data/plugin/plugin-hub/catalog/bundles").exists())
            self.assertEqual((root / "data/plugin/plugin-hub/catalog/catalog.json").read_bytes(),
                             (self._cat_v11 / "catalog.json").read_bytes())
            self.assertEqual(inst.installed(), {"demoapp": "1.0.0"})
            self.assertEqual(user_data.read_text(encoding="utf-8"), "important")

            # Refuses silent key swap without --rotate-trust-anchor
            with self.assertRaises(deploy_mod.DeployError) as silent_swap:
                deploy_mod.deploy_upgrade(
                    user_id="u10001",
                    catalog_dir=self._cat_v2_newkey,
                    root=root,
                )
            self.assertEqual(silent_swap.exception.code, "CATALOG_VERIFICATION_FAILED")

            with self.assertRaises(deploy_mod.DeployError) as key_differs:
                deploy_mod.deploy_upgrade(
                    user_id="u10001",
                    catalog_dir=self._cat_v2_newkey,
                    root=root,
                    trusted_public_key=self._pub_v2,
                )
            self.assertEqual(key_differs.exception.code, "TRUST_ANCHOR_MISMATCH")

            # Rotation requires an explicit trust source
            with patch.object(fs_primitives, "EMBEDDED_OFFICIAL_PUBLIC_KEY_SHA256", self._fp_v2), \
                    self.assertRaises(deploy_mod.DeployError) as rot_no_src:
                deploy_mod.deploy_upgrade(
                    user_id="u10001",
                    catalog_dir=self._cat_v2_newkey,
                    root=root,
                    rotate_trust_anchor=True,
                )
            self.assertEqual(rot_no_src.exception.code, "TRUST_SOURCE_REQUIRED")

            # Mid-flight failure during rotation rolls back old anchor, catalog, native-access, and native-projections!
            access_file = root / "data/plugin/plugin-hub/native-access.json"
            proj_file = root / "data/plugin/plugin-hub/native-projections.json"
            orig_access = b'{"user_id":"u10001","allowed_users":["u10001","u10099"]}\n'
            orig_proj = b'{"xmhub_demoapp":{"status":"running"}}\n'
            access_file.write_bytes(orig_access)
            proj_file.write_bytes(orig_proj)

            stale_upgrade_dir = root / "data/plugin/plugin-hub/.deploy-backup-88888"
            stale_upgrade_dir.mkdir(parents=True, exist_ok=True)
            (stale_upgrade_dir / "marker.txt").write_text("stale", encoding="utf-8")

            def _boom(_root: Path) -> None:
                proj_file.write_bytes(b"{}\n")
                raise RuntimeError("simulated mid-upgrade failure")

            with self.assertRaises(deploy_mod.DeployError):
                deploy_mod.deploy_upgrade(
                    user_id="u10001",
                    catalog_dir=self._cat_v2_newkey,
                    root=root,
                    trusted_public_key=self._pub_v2,
                    rotate_trust_anchor=True,
                    _post_install_hook=_boom,
                )
            self.assertTrue(stale_upgrade_dir.is_dir())
            self.assertEqual(anchor.read_bytes(), self._pub_v1.read_bytes())
            self.assertEqual(access_file.read_bytes(), orig_access)
            self.assertEqual(proj_file.read_bytes(), orig_proj)
            self.assertFalse((root / "data/plugin/plugin-hub/catalog/bundles").exists())
            self.assertEqual((root / "data/plugin/plugin-hub/catalog/catalog.json").read_bytes(),
                             (self._cat_v11 / "catalog.json").read_bytes())

            replace_path = deploy_mod._replace_tree_or_file

            def fail_catalog_restore(src: Path, dst: Path, **kwargs) -> None:
                if src.name == "catalog" and src.parent.name.startswith(".deploy-backup-"):
                    raise OSError("simulated catalog restore failure")
                replace_path(src, dst, **kwargs)

            with patch.object(deploy_mod, "_replace_tree_or_file", side_effect=fail_catalog_restore):
                with self.assertRaises(deploy_mod.DeployError) as incomplete:
                    deploy_mod.deploy_upgrade(
                        user_id="u10001", catalog_dir=self._cat_v11, root=root, _post_install_hook=_boom,
                    )
            self.assertEqual(incomplete.exception.code, "ROLLBACK_INCOMPLETE")
            backup = Path(incomplete.exception.details["backupPath"])
            self.assertEqual((backup / "catalog/catalog.json").read_bytes(), (self._cat_v11 / "catalog.json").read_bytes())

            # Successful explicit rotation cleans pre-existing stale deploy backups
            up2 = deploy_mod.deploy_upgrade(
                user_id="u10001",
                catalog_dir=self._cat_v2_newkey,
                root=root,
                trusted_public_key=self._pub_v2,
                rotate_trust_anchor=True,
            )
            self.assertEqual(up2["trustAnchor"]["action"], "rotated")
            self.assertEqual(up2["trustAnchor"]["previousSha256"], self._fp_v1)
            self.assertEqual(up2["trustAnchor"]["sha256"], self._fp_v2)
            self.assertEqual(anchor.read_bytes(), self._pub_v2.read_bytes())
            self.assertFalse(stale_upgrade_dir.exists())
            self.assertCountEqual(up2["cleanedStaleBackups"], [stale_upgrade_dir.name, backup.name])

            # Deleting trust anchor blocks future upgrades (never silently re-trusts!)
            anchor.unlink()
            with self.assertRaises(deploy_mod.DeployError) as missing_anchor:
                deploy_mod.deploy_upgrade(
                    user_id="u10001",
                    catalog_dir=self._cat_v2_newkey,
                    root=root,
                    trusted_public_key=self._pub_v2,
                )
            self.assertEqual(missing_anchor.exception.code, "TRUST_ANCHOR_MISSING")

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

            with patch.object(native_paths, "SOURCE", Path(tmp) / "different-checkout"):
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
        self.assertEqual(deploy_mod.TRUST_ANCHOR_PATH, fs_primitives.TRUSTED_PUBLIC_KEY_POSIX)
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
                with patch.object(native_paths, "SOURCE", work / "no-catalog"):
                    deploy_mod._resolve_cli_catalog(None)
            self.assertEqual(cat_exc.exception.code, "CATALOG_REQUIRED")

            human_out = io.StringIO()
            with patch.object(native_paths, "SOURCE", unpacked), \
                    patch.object(fs_primitives, "EMBEDDED_OFFICIAL_PUBLIC_KEY_SHA256", self._fp_v1), \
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

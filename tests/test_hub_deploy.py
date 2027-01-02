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
        with tempfile.TemporaryDirectory() as tmp, patch.object(deploy_mod, "EMBEDDED_OFFICIAL_PUBLIC_KEY_SHA256", None):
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
            deploy_mod, "EMBEDDED_OFFICIAL_PUBLIC_KEY_SHA256", self._fp_v1,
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
            anchor = root / deploy_mod.TRUSTED_PUBLIC_KEY_POSIX.lstrip("/")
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
            anchor = root / deploy_mod.TRUSTED_PUBLIC_KEY_POSIX.lstrip("/")
            self.assertEqual(anchor.read_bytes(), self._pub_v2.read_bytes())
            repeated = deploy_mod.deploy_install(
                user_id="u10001", catalog_dir=self._cat_v2_newkey, root=root, trust_catalog_key=True,
            )
            self.assertEqual(repeated["trustAnchor"]["action"], "reused")

            with patch.object(deploy_mod, "EMBEDDED_OFFICIAL_PUBLIC_KEY_SHA256", self._fp_v1):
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
            with patch.object(deploy_mod, "EMBEDDED_OFFICIAL_PUBLIC_KEY_SHA256", self._fp_v1):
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
            with patch.object(deploy_mod, "EMBEDDED_OFFICIAL_PUBLIC_KEY_SHA256", self._fp_v1):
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
                with patch.object(deploy_mod.native_entry, "SOURCE", root / deploy_mod.CURRENT_POSIX.lstrip("/")):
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
            with patch.object(deploy_mod, "EMBEDDED_OFFICIAL_PUBLIC_KEY_SHA256", self._fp_v2), \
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


if __name__ == "__main__":
    unittest.main()

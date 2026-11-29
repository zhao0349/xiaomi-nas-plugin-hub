"""Tests for hub.deploy one-click deployment, preflight, trust anchor, repair, uninstall & scripts/deploy.sh."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from hub import deploy as deploy_mod
from hub.installer import HubInstaller
from hub.security import LanAuthManager
from hub.signing import ensure_signing_key, pack_deterministic_zip, sha256_digest, sign_detached


def _build_full_signed_catalog(
    work_dir: Path,
    *,
    name_prefix: str = "cat",
    version: str = "1.0.0",
    plugin_id: str = "demoapp",
) -> tuple[Path, Path, str]:
    """Create a complete verifiable catalog matching verify_signed_catalog_dir rules."""
    key_dir = work_dir / f"{name_prefix}-keys"
    priv_key = key_dir / "signing.pem"
    pub_key_ext = key_dir / "external-public.pem"
    fp = ensure_signing_key(priv_key, pub_key_ext, create=True)

    cat_dir = work_dir / f"{name_prefix}-catalog"
    cat_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(pub_key_ext, cat_dir / "repository-public.pem")
    (cat_dir / "repository-public.sha256").write_text(fp + "\n", encoding="ascii")

    src_bundle = work_dir / f"{name_prefix}-src-{plugin_id}-{version}"
    (src_bundle / "runtime").mkdir(parents=True, exist_ok=True)
    (src_bundle / "ui").mkdir(parents=True, exist_ok=True)
    (src_bundle / "config").mkdir(parents=True, exist_ok=True)
    (src_bundle / "runtime" / "server.py").write_text(f"# {plugin_id} {version}\n", encoding="utf-8")
    (src_bundle / "ui" / "index.html").write_text(f"<h1>{plugin_id} {version}</h1>\n", encoding="utf-8")
    (src_bundle / "icon").write_bytes(b"\x89PNG\r\n\x1a\n")
    svc = f"xiaomi-{plugin_id}.service"
    ngx = f"xiaomi-{plugin_id}.conf"
    (src_bundle / "config" / svc).write_text("[Service]\nEnvironment=NAS_USER=__NAS_USER_ID__\n", encoding="utf-8")
    (src_bundle / "config" / ngx).write_text("# user=__NAS_USER_ID__ uid=__NAS_UID__\n", encoding="utf-8")
    manifest = {
        "schemaVersion": 1,
        "id": plugin_id,
        "name": f"示例插件 {version}",
        "version": version,
        "pluginId": 12001,
        "port": 19001,
        "paths": {"releaseRoot": f"/data/plugin/{plugin_id}", "uiKey": plugin_id, "iconName": f"{plugin_id}.icon"},
        "service": svc,
        "nginx": ngx,
        "healthPath": "/healthz",
        "registry": {"icon": f"/icon/{plugin_id}.icon", "frontend": {"title": "示例插件", "type": "url", "sortid": 12001}, "info": {"tags": ["tool"], "publisher": "community"}},
    }
    (src_bundle / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    bundle_rel = f"bundles/{plugin_id}-{version}.bundle.zip"
    sig_rel = f"{bundle_rel}.sig"
    icon_rel = f"icons/{plugin_id}.png"
    bundle_file = cat_dir / bundle_rel
    sig_file = cat_dir / sig_rel
    icon_file = cat_dir / icon_rel
    icon_file.parent.mkdir(parents=True, exist_ok=True)
    icon_file.write_bytes(b"\x89PNG\r\n\x1a\n")
    pack_deterministic_zip(src_bundle, bundle_file)
    sign_detached(bundle_file, priv_key, sig_file)

    catalog = {
        "schemaVersion": 1,
        "name": "测试目录",
        "generatedAt": 1762420000,
        "packages": [
            {
                "id": plugin_id,
                "name": f"示例插件 {version}",
                "version": version,
                "summary": "离线验证包",
                "category": "files",
                "navigation": {"entryPath": f"/plugin/u10001/{plugin_id}/index.html#/"},
                "bundle": bundle_rel,
                "signature": sig_rel,
                "sha256": sha256_digest(bundle_file),
                "icon": icon_rel,
                "channel": "stable",
            }
        ],
    }
    cat_json = cat_dir / "catalog.json"
    cat_json.write_text(json.dumps(catalog, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    sign_detached(cat_json, priv_key, cat_dir / "catalog.json.sig")

    sum_lines = []
    for p in sorted(cat_dir.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(cat_dir).as_posix()
        if rel in ("SHA256SUMS.txt", "verification.json"):
            continue
        sum_lines.append(f"{sha256_digest(p)}  {rel}\n")
    (cat_dir / "SHA256SUMS.txt").write_text("".join(sum_lines), encoding="ascii")
    return cat_dir, pub_key_ext, fp


def _snapshot_tree(root: Path) -> dict[str, bytes | None]:
    snap: dict[str, bytes | None] = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        snap[rel] = p.read_bytes() if (p.is_file() and not p.is_symlink()) else None
    return snap


class HubDeployTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp_dir = tempfile.TemporaryDirectory()
        cls._work = Path(cls._tmp_dir.name)
        cls._cat_v1, cls._pub_v1, cls._fp_v1 = _build_full_signed_catalog(cls._work, name_prefix="v1", version="1.0.0")
        cls._cat_v2_same_key = cls._work / "v2-same-key"
        cls._cat_v2_same_key.mkdir(parents=True, exist_ok=True)
        # Build v1.1.0 signed with v1 key
        src_v11, _, fp_same = _build_full_signed_catalog(cls._work, name_prefix="v2same", version="1.1.0")
        # Copy same-key signature? Easier: sign v1.1.0 using v1-keys/signing.pem directly
        priv_v1 = cls._work / "v1-keys/signing.pem"
        src_dir = cls._work / "v2same-src-demoapp-1.1.0"
        cat_11 = cls._cat_v2_same_key / "catalog"
        cat_11.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(cls._pub_v1, cat_11 / "repository-public.pem")
        (cat_11 / "repository-public.sha256").write_text(cls._fp_v1 + "\n", encoding="ascii")
        b_file = cat_11 / "bundles/demoapp-1.1.0.bundle.zip"
        s_file = cat_11 / "bundles/demoapp-1.1.0.bundle.zip.sig"
        i_file = cat_11 / "icons/demoapp.png"
        i_file.parent.mkdir(parents=True, exist_ok=True)
        i_file.write_bytes(b"\x89PNG\r\n\x1a\n")
        pack_deterministic_zip(src_dir, b_file)
        sign_detached(b_file, priv_v1, s_file)
        cat_obj = json.loads((src_v11 / "catalog.json").read_text(encoding="utf-8"))
        cat_obj["packages"][0]["sha256"] = sha256_digest(b_file)
        cat_json = cat_11 / "catalog.json"
        cat_json.write_text(json.dumps(cat_obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        sign_detached(cat_json, priv_v1, cat_11 / "catalog.json.sig")
        sums = [
            f"{sha256_digest(p)}  {p.relative_to(cat_11).as_posix()}\n"
            for p in sorted(cat_11.rglob("*"))
            if p.is_file()
        ]
        (cat_11 / "SHA256SUMS.txt").write_text("".join(sums), encoding="ascii")
        cls._cat_v11 = cat_11
        cls._cat_v2_newkey, cls._pub_v2, cls._fp_v2 = _build_full_signed_catalog(cls._work, name_prefix="v2new", version="2.0.0")
        assert fp_same != cls._fp_v1

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp_dir.cleanup()

    def test_preflight_is_read_only_and_reports_checks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "nas"
            root.mkdir()
            before = _snapshot_tree(root)
            res = deploy_mod.run_preflight(root, user_id="u10001")
            after = _snapshot_tree(root)
            self.assertEqual(before, after)
            self.assertTrue(res["ok"])
            self.assertTrue(res["isolatedRoot"])
            check_ids = {c["id"] for c in res["checks"]}
            self.assertTrue({"user_id", "root_privilege", "python_version", "openssl", "disk_space", "system_paths", "trust_anchor"} <= check_ids)

            bad = deploy_mod.run_preflight(root, user_id="../evil")
            self.assertFalse(bad["ok"])

            stale_dir = root / "data/plugin/plugin-hub/.deploy-backup-99999"
            stale_dir.mkdir(parents=True)
            before_stale = _snapshot_tree(root)
            res_stale = deploy_mod.run_preflight(root, user_id="u10001")
            self.assertEqual(before_stale, _snapshot_tree(root))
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
            self.assertEqual(_snapshot_tree(root), {})

    def test_embedded_fingerprint_authenticates_first_install(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            deploy_mod, "EMBEDDED_OFFICIAL_PUBLIC_KEY_SHA256", self._fp_v1,
        ):
            root = Path(tmp)
            with self.assertRaises(deploy_mod.DeployError) as mismatch:
                deploy_mod.deploy_install(user_id="u10001", catalog_dir=self._cat_v2_newkey, root=root)
            self.assertEqual(mismatch.exception.code, "TRUST_ANCHOR_FINGERPRINT_MISMATCH")
            self.assertEqual(_snapshot_tree(root), {})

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

            rotated = deploy_mod.deploy_upgrade(
                user_id="u10001", catalog_dir=self._cat_v1, root=root, trust_catalog_key=True, rotate_trust_anchor=True,
            )
            self.assertEqual(rotated["trustAnchor"]["action"], "rotated")
            self.assertEqual(rotated["trustAnchor"]["previousSha256"], self._fp_v2)
            self.assertEqual(anchor.read_bytes(), self._pub_v1.read_bytes())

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
                self.assertEqual(_snapshot_tree(root), {})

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
                catalog_dir=root / "data/plugin/plugin-hub/catalog",
                public_key=anchor,
                user_id="u10001",
                root=root,
                execute_system=False,
            )
            inst.install("demoapp")
            self.assertTrue((root / "data/plugin/plugin-hub/current/scripts/deploy.sh").is_file())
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
            self.assertTrue((root / "data/plugin/plugin-hub/catalog/bundles/demoapp-1.1.0.bundle.zip").is_file())
            self.assertFalse((root / "data/plugin/plugin-hub/catalog/bundles/demoapp-1.0.0.bundle.zip").exists())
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
            self.assertTrue((root / "data/plugin/plugin-hub/catalog/bundles/demoapp-1.1.0.bundle.zip").is_file())
            self.assertFalse((root / "data/plugin/plugin-hub/catalog/bundles/demoapp-2.0.0.bundle.zip").exists())

            replace_path = deploy_mod._replace_tree_or_file

            def fail_catalog_restore(src: Path, dst: Path) -> None:
                if src.name == "catalog" and src.parent.name.startswith(".deploy-backup-"):
                    raise OSError("simulated catalog restore failure")
                replace_path(src, dst)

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
                catalog_dir=root / "data/plugin/plugin-hub/catalog",
                public_key=anchor,
                user_id="u10001",
                root=root,
                execute_system=False,
            )
            inst.install("demoapp")

            # Simulate deleted nginx config & volatile UI dirs
            (root / "etc/nginx/conf.d/luci/xiaomi-plugin-hub.conf").unlink()
            shutil.rmtree(root / "home/u10001/plugin/demoapp")

            stale_repair_dir = root / "data/plugin/plugin-hub/.deploy-backup-99999"
            stale_repair_dir.mkdir(parents=True, exist_ok=True)
            (stale_repair_dir / "marker.txt").write_text("stale", encoding="utf-8")

            dry_rep = deploy_mod.deploy_repair(user_id="u10001", root=root, dry_run=True)
            self.assertTrue(dry_rep["dryRun"])
            self.assertFalse((root / "etc/nginx/conf.d/luci/xiaomi-plugin-hub.conf").exists())
            self.assertTrue(stale_repair_dir.is_dir())

            with patch.object(deploy_mod.native_entry, "SOURCE", Path(tmp) / "different-checkout"):
                rep = deploy_mod.deploy_repair(user_id="u10001", root=root)
            self.assertTrue(rep["ok"])
            self.assertFalse(stale_repair_dir.exists())
            self.assertEqual(rep.get("cleanedStaleBackups"), [".deploy-backup-99999"])
            preflight_after = deploy_mod.run_preflight(root, user_id="u10001")
            self.assertFalse(any(c["id"] == "stale_deploy_backup" for c in preflight_after["checks"]))
            self.assertTrue((root / "etc/nginx/conf.d/luci/xiaomi-plugin-hub.conf").is_file())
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


if __name__ == "__main__":
    unittest.main()

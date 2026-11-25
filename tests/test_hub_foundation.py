"""Offline verification for M1a bundle-v1 signing, registry locking, and isolated installation."""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]

from hub.installer import HubError, HubInstaller
from hub.manifest import load_verified_catalog, validate_manifest
from hub.registry import RegistryCoordinator, RegistryError
from hub.security import SecurityBoundaryError
from hub.signing import (
    SignatureError,
    ensure_signing_key,
    pack_deterministic_zip,
    sha256_digest,
    sign_detached,
)


def _build_sample_catalog(
    work_dir: Path,
    plugin_id: str = "demoapp",
    version: str = "0.1.0",
    numeric_id: int = 12001,
    port: int = 19001,
) -> tuple[Path, Path]:
    key_path = work_dir / "keys" / "test-signing.pem"
    catalog_dir = work_dir / "catalog"
    pub_key = catalog_dir / "repository-public.pem"
    ensure_signing_key(key_path, pub_key, create=True)

    src_bundle = work_dir / f"src-{plugin_id}-{version}"
    (src_bundle / "runtime").mkdir(parents=True, exist_ok=True)
    (src_bundle / "ui").mkdir(parents=True, exist_ok=True)
    (src_bundle / "config").mkdir(parents=True, exist_ok=True)

    (src_bundle / "runtime" / "server.py").write_text(f"# {plugin_id} {version}\n", encoding="utf-8")
    (src_bundle / "ui" / "index.html").write_text(f"<h1>{plugin_id} {version}</h1>\n", encoding="utf-8")
    (src_bundle / "icon").write_bytes(b"\x89PNG\r\n\x1a\n")
    service_name = f"xiaomi-{plugin_id}.service"
    nginx_name = f"xiaomi-{plugin_id}.conf"
    (src_bundle / "config" / service_name).write_text(
        "[Service]\nEnvironment=NAS_USER=__NAS_USER_ID__\n", encoding="utf-8"
    )
    (src_bundle / "config" / nginx_name).write_text(
        "# user=__NAS_USER_ID__ uid=__NAS_UID__\n", encoding="utf-8"
    )

    manifest = {
        "schemaVersion": 1,
        "id": plugin_id,
        "name": "示例插件",
        "version": version,
        "pluginId": numeric_id,
        "port": port,
        "paths": {
            "releaseRoot": f"/data/plugin/{plugin_id}",
            "uiKey": plugin_id,
            "iconName": f"{plugin_id}.icon",
        },
        "service": service_name,
        "nginx": nginx_name,
        "healthPath": "/healthz",
        "registry": {
            "icon": f"/icon/{plugin_id}.icon",
            "frontend": {"title": "示例插件", "type": "url", "sortid": numeric_id},
            "info": {"tags": ["tool"], "publisher": "community"},
        },
    }
    validate_manifest(manifest)
    (src_bundle / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    bundle_rel = f"bundles/{plugin_id}-{version}.bundle.zip"
    sig_rel = f"{bundle_rel}.sig"
    icon_rel = f"icons/{plugin_id}.png"
    bundle_file = catalog_dir / bundle_rel
    sig_file = catalog_dir / sig_rel
    icon_file = catalog_dir / icon_rel
    icon_file.parent.mkdir(parents=True, exist_ok=True)
    icon_file.write_bytes(b"\x89PNG\r\n\x1a\n")

    pack_deterministic_zip(src_bundle, bundle_file)
    sign_detached(bundle_file, key_path, sig_file)

    catalog = {
        "schemaVersion": 1,
        "name": "测试插件目录",
        "generatedAt": 1762420000,
        "packages": [
            {
                "id": plugin_id,
                "name": "示例插件",
                "version": version,
                "summary": "离线隔离验证包",
                "bundle": bundle_rel,
                "signature": sig_rel,
                "sha256": sha256_digest(bundle_file),
                "icon": icon_rel,
                "channel": "stable",
            }
        ],
    }
    catalog_path = catalog_dir / "catalog.json"
    catalog_path.write_text(json.dumps(catalog, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    sign_detached(catalog_path, key_path, catalog_dir / "catalog.json.sig")
    return catalog_dir, pub_key


class HubFoundationTest(unittest.TestCase):
    def test_signature_verification_rejects_tampered_catalog(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            catalog_dir, pub_key = _build_sample_catalog(work)
            loaded = load_verified_catalog(catalog_dir, pub_key)
            self.assertEqual(loaded["packages"][0]["id"], "demoapp")

            catalog_path = catalog_dir / "catalog.json"
            catalog_path.write_text(
                catalog_path.read_text(encoding="utf-8").replace("示例插件", "篡改名称"),
                encoding="utf-8",
            )
            with self.assertRaises(SignatureError):
                load_verified_catalog(catalog_dir, pub_key)

    def test_registry_preserves_official_entries_and_detects_conflicts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            reg_path = root / "data/plugin/u10001.list"
            lock_path = root / "run/lock/minas-plugin-restore.lock"
            reg_path.parent.mkdir(parents=True, exist_ok=True)
            initial = {
                "baidupan": {"status": "running", "info": {"plugin": "baidupan", "id": 1, "port": "9000"}},
                "xunlei": {"status": "running", "info": {"plugin": "xunlei", "id": 2, "port": "9200"}},
                "communitystore": {
                    "status": "running",
                    "info": {"plugin": "communitystore", "id": 11002, "port": "18119"},
                },
            }
            reg_path.write_text(json.dumps(initial), encoding="utf-8")

            coord = RegistryCoordinator(reg_path, lock_path)
            with self.assertRaises(RegistryError):
                coord.upsert_plugin(
                    {
                        "id": "conflict-id",
                        "name": "冲突插件",
                        "version": "1.0.0",
                        "pluginId": 1,
                        "port": 19999,
                        "registry": {},
                    },
                    "u10001",
                )
            with self.assertRaises(RegistryError):
                coord.upsert_plugin(
                    {
                        "id": "conflict-port",
                        "name": "冲突端口",
                        "version": "1.0.0",
                        "pluginId": 999,
                        "port": 9200,
                        "registry": {},
                    },
                    "u10001",
                )

    def test_isolated_install_upgrade_and_uninstall_preserve_official_apps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            nas_root = work / "nas-root"
            reg_path = nas_root / "data/plugin/u10001.list"
            reg_path.parent.mkdir(parents=True, exist_ok=True)
            reg_path.write_text(
                json.dumps(
                    {
                        "baidupan": {
                            "status": "running",
                            "info": {"plugin": "baidupan", "id": 1, "version": "2.0.0", "port": "9000"},
                        },
                        "xunlei": {
                            "status": "running",
                            "info": {"plugin": "xunlei", "id": 2, "version": "3.1.0", "port": "9200"},
                        },
                    }
                ),
                encoding="utf-8",
            )

            catalog_dir, pub_key = _build_sample_catalog(work, version="0.1.0")
            installer = HubInstaller(
                catalog_dir, pub_key, user_id="10001", root=nas_root, execute_system=False
            )
            res = installer.install("demoapp")
            self.assertEqual(res["version"], "0.1.0")
            self.assertTrue((nas_root / "home/u10001/plugin/demoapp/src/ui/index.html").is_file())
            self.assertTrue((nas_root / "data/plugin/www/u10001/demoapp/index.html").is_file())
            self.assertIn(
                "NAS_USER=u10001",
                (nas_root / "etc/systemd/system/xiaomi-demoapp.service").read_text(encoding="utf-8"),
            )

            # Upgrade to 0.2.0
            catalog_dir, pub_key = _build_sample_catalog(work, version="0.2.0")
            installer = HubInstaller(
                catalog_dir, pub_key, user_id="10001", root=nas_root, execute_system=False
            )
            res_up = installer.install("demoapp")
            self.assertEqual(res_up["version"], "0.2.0")
            self.assertIn(
                "0.2.0",
                (nas_root / "home/u10001/plugin/demoapp/src/ui/index.html").read_text(encoding="utf-8"),
            )

            inv = installer.inventory()
            self.assertEqual(inv["demoapp"], {"version": "0.2.0", "managed": True})
            self.assertEqual(inv["baidupan"], {"version": "2.0.0", "managed": False})

            # Refuse to uninstall official app
            with self.assertRaises(HubError):
                installer.uninstall("baidupan")

            # Uninstall demoapp and verify official apps remain intact
            installer.uninstall("demoapp")
            final_reg = json.loads(reg_path.read_text(encoding="utf-8"))
            self.assertIn("baidupan", final_reg)
            self.assertIn("xunlei", final_reg)
            self.assertNotIn("demoapp", final_reg)
            self.assertFalse((nas_root / "etc/systemd/system/xiaomi-demoapp.service").exists())

    def test_rollback_preserves_concurrent_registry_updates_and_previous_entry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            nas_root = work / "nas-root"
            reg_path = nas_root / "data/plugin/u10001.list"
            reg_path.parent.mkdir(parents=True, exist_ok=True)
            reg_path.write_text(
                json.dumps(
                    {
                        "baidupan": {
                            "status": "running",
                            "info": {"plugin": "baidupan", "id": 1, "version": "2.0.0", "port": "9000"},
                        }
                    }
                ),
                encoding="utf-8",
            )

            catalog_dir, pub_key = _build_sample_catalog(work, version="0.1.0")
            installer = HubInstaller(
                catalog_dir, pub_key, user_id="10001", root=nas_root, execute_system=False
            )

            # Simulate another writer inserting `otherapp` during _run_cmd, followed by nginx -t failure
            def fake_run_cmd(cmd: list[str]) -> None:
                if cmd == ["nginx", "-t"]:
                    installer.registry.upsert_plugin(
                        {
                            "id": "otherapp",
                            "name": "并发其他插件",
                            "version": "1.2.3",
                            "pluginId": 13001,
                            "port": 19301,
                            "registry": {},
                        },
                        "u10001",
                    )
                    raise HubError("nginx -t failed")

            with patch.object(installer, "_run_cmd", side_effect=fake_run_cmd):
                with self.assertRaises(HubError):
                    installer.install("demoapp")

            reg_after_fail = json.loads(reg_path.read_text(encoding="utf-8"))
            self.assertIn("baidupan", reg_after_fail)
            self.assertIn("otherapp", reg_after_fail)
            self.assertNotIn("demoapp", reg_after_fail)

            # Now install demoapp 0.1.0, then fail during upgrade to 0.2.0 after registry upsert
            installer.install("demoapp")
            catalog_dir_v2, pub_key_v2 = _build_sample_catalog(work, version="0.2.0")
            installer_v2 = HubInstaller(
                catalog_dir_v2, pub_key_v2, user_id="10001", root=nas_root, execute_system=False
            )

            def fail_state_write(target: Path, payload: object, mode: int = 0o644) -> None:
                installer_v2.registry.upsert_plugin(
                    {
                        "id": "thirdapp",
                        "name": "第三个插件",
                        "version": "0.5.0",
                        "pluginId": 13002,
                        "port": 19302,
                        "registry": {},
                    },
                    "u10001",
                )
                raise OSError("disk full writing state")

            with patch("hub.installer.atomic_write_json", side_effect=fail_state_write):
                with self.assertRaises(HubError):
                    installer_v2.install("demoapp")

            reg_after_upgrade_fail = json.loads(reg_path.read_text(encoding="utf-8"))
            self.assertEqual(reg_after_upgrade_fail["demoapp"]["info"]["version"], "0.1.0")
            self.assertIn("otherapp", reg_after_upgrade_fail)
            self.assertIn("thirdapp", reg_after_upgrade_fail)

    def test_uninstall_rejects_invalid_plugin_id_and_manifest_id_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            nas_root = work / "nas-root"
            (nas_root / "data/plugin").mkdir(parents=True, exist_ok=True)
            catalog_dir, pub_key = _build_sample_catalog(work, plugin_id="demoapp", version="0.1.0")
            installer = HubInstaller(
                catalog_dir, pub_key, user_id="u10001", root=nas_root, execute_system=False
            )
            installer.install("demoapp")

            for bad_id in ("../escape", "demo/app", "", "DEMOAPP"):
                with self.assertRaises(HubError):
                    installer.uninstall(bad_id)

            # A state file whose manifest["id"] differs from package_id MUST fail before deleting demoapp
            spoof_state = installer.state_dir / "otherapp.json"
            demo_state = json.loads((installer.state_dir / "demoapp.json").read_text(encoding="utf-8"))
            spoof_state.write_text(json.dumps(demo_state), encoding="utf-8")
            with self.assertRaisesRegex(HubError, "manifest id mismatch"):
                installer.uninstall("otherapp")
            self.assertTrue((installer.state_dir / "demoapp.json").is_file())

            # Symlinked state/<id>.json MUST be rejected by both _read_state_file and uninstall()
            outside_state = work / "outside-evilapp.json"
            evil_doc = json.loads(json.dumps(demo_state))
            evil_doc["manifest"]["id"] = "evilapp"
            outside_state.write_text(json.dumps(evil_doc), encoding="utf-8")
            sym_state = installer.state_dir / "evilapp.json"
            try:
                sym_state.symlink_to(outside_state)
            except OSError:
                sym_state = None
            if sym_state is not None:
                with self.assertRaises(SecurityBoundaryError):
                    installer._read_state_file(sym_state)
                with self.assertRaisesRegex(HubError, "not managed by Plugin Hub"):
                    installer.uninstall("evilapp")
                self.assertTrue((installer.state_dir / "demoapp.json").is_file())
                self.assertTrue(outside_state.is_file())

    def test_registry_rejects_symlinks_installer_community_only_live_and_catalog_build_verify(self) -> None:
        from hub.registry import RegistryCoordinator, RegistryError
        from scripts.build_catalog import build_catalog
        from scripts.verify_release import VerificationError, verify_release_catalog
        from tests.test_motrix_adapter import _create_fake_minas_checkout

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            target_file = work / "outside.txt"
            target_file.write_text("secret", encoding="utf-8")
            lock_sym = work / "lock.sym"
            reg_sym = work / "reg.sym"
            reg_real = work / "reg.list"
            lock_real = work / "real.lock"
            try:
                lock_sym.symlink_to(target_file)
                reg_sym.symlink_to(target_file)
                can_symlink = True
            except OSError:
                can_symlink = False

            if can_symlink:
                coord_lock_sym = RegistryCoordinator(reg_real, lock_sym)
                with self.assertRaises(RegistryError):
                    coord_lock_sym.load()
                coord_reg_sym = RegistryCoordinator(reg_sym, lock_real)
                with self.assertRaises(RegistryError):
                    coord_reg_sym.load()
                with self.assertRaises(RegistryError):
                    coord_reg_sym.restore_plugin_entry("demoapp", None)

            minas = _create_fake_minas_checkout(work)
            cat_dir = work / "cat"
            key_file = work / "keys" / "cat.pem"
            build_catalog(
                minas_dir=minas,
                output_dir=cat_dir,
                signing_key=key_file,
                create_key=True,
                allow_unverified_source=True,
                plugin_ids=["devicemanager", "dockerctl"],
            )
            self.assertTrue((cat_dir / "bundles" / "dockerctl-1.0.0-hub.2.bundle.zip").is_file())

            # Partial rebuild into the same output_dir cleans stale bundles and icons
            build_catalog(
                minas_dir=minas,
                output_dir=cat_dir,
                signing_key=key_file,
                allow_unverified_source=True,
                plugin_ids=["devicemanager"],
            )
            self.assertFalse((cat_dir / "bundles" / "dockerctl-1.0.0-hub.2.bundle.zip").exists())
            verify_release_catalog(cat_dir, repo_root=None)

            # Failed rebuild (e.g. market plugin requested without --market-dir) MUST preserve the prior signed catalog intact
            before_catalog = (cat_dir / "catalog.json").read_bytes()
            before_sig = (cat_dir / "catalog.json.sig").read_bytes()
            before_sums = (cat_dir / "SHA256SUMS.txt").read_bytes()
            with self.assertRaisesRegex(RuntimeError, "pass --market-dir"):
                build_catalog(
                    minas_dir=minas,
                    output_dir=cat_dir,
                    signing_key=key_file,
                    allow_unverified_source=True,
                    plugin_ids=["webdav"],
                )
            self.assertEqual((cat_dir / "catalog.json").read_bytes(), before_catalog)
            self.assertEqual((cat_dir / "catalog.json.sig").read_bytes(), before_sig)
            self.assertEqual((cat_dir / "SHA256SUMS.txt").read_bytes(), before_sums)
            dm_bundle_rel = json.loads(before_catalog.decode("utf-8"))["packages"][0]["bundle"]
            self.assertTrue((cat_dir / dm_bundle_rel).is_file())
            verify_release_catalog(cat_dir, repo_root=None)

            # Injecting an undeclared .zip into SHA256SUMS.txt MUST be rejected by verify_release_catalog
            rogue_zip = cat_dir / "bundles" / "rogue.bundle.zip"
            rogue_zip.write_bytes(b"PK\x05\x06" + b"\x00" * 18)
            from hub.signing import sha256_digest
            sums_path = cat_dir / "SHA256SUMS.txt"
            sums_path.write_text(
                sums_path.read_text(encoding="utf-8") + f"{sha256_digest(rogue_zip)}  bundles/rogue.bundle.zip\n",
                encoding="ascii",
            )
            with self.assertRaisesRegex(VerificationError, "Undeclared artifacts"):
                verify_release_catalog(cat_dir, repo_root=None)

            nas_root = work / "nas-root"
            (nas_root / "data" / "plugin" / "plugin-hub").mkdir(parents=True, exist_ok=True)
            inst = HubInstaller(cat_dir, cat_dir / "repository-public.pem", "u10001", root=nas_root, execute_system=False)
            self.assertFalse(inst.community_only)
            (nas_root / "data" / "plugin" / "plugin-hub" / "native-access.json").write_text(
                json.dumps({"user_id": "u10001", "allowed_users": ["u10001"]}),
                encoding="utf-8",
            )
            self.assertTrue(inst.community_only)

            # Running HubInstaller from hub_current MUST NOT remove/backup hub_current even on install failure
            import hub.installer as installer_mod
            hub_current = nas_root / "data" / "plugin" / "plugin-hub" / "current"
            (hub_current / "hub").mkdir(parents=True, exist_ok=True)
            removed_paths: list[Path] = []
            orig_remove = installer_mod._remove_path

            def spy_remove(p: Path) -> None:
                removed_paths.append(p)
                orig_remove(p)

            with (
                patch.object(installer_mod, "HUB_PACKAGE_DIR", hub_current / "hub"),
                patch.object(installer_mod, "_remove_path", side_effect=spy_remove),
                patch.object(inst, "_run_cmd", side_effect=HubError("simulated nginx -t fail")),
            ):
                with self.assertRaises(HubError):
                    inst.install("devicemanager")
            self.assertNotIn(hub_current, removed_paths)
            self.assertTrue((hub_current / "hub").is_dir())

    def test_round2_audit_installer_manifest_service_and_verify_release_hardening(self) -> None:
        from hub.manifest import validate_manifest
        from hub.signing import SignatureError
        from scripts.build_catalog import build_catalog
        from scripts.verify_release import FORBIDDEN_NAMES, VerificationError, verify_release_catalog
        from tests.test_motrix_adapter import _create_fake_minas_checkout

        # 1. hub-store systemd unit passes NATIVE_ACCESS_FILE
        unit_text = (REPO_ROOT / "adapters" / "hub-store" / "xiaomi-plugin-hub.service").read_text(encoding="utf-8")
        self.assertIn("Environment=NATIVE_ACCESS_FILE=/data/plugin/plugin-hub/native-access.json", unit_text)

        # 2. verify_release FORBIDDEN_NAMES blocks M5 credential & state files
        for name in (
            "gateway-proxy-token",
            "session-signing.key",
            "native-access.json",
            "lan-auth.json",
            "revoked-sessions.json",
            "webdav-secrets.json",
            "cloudsync-state.json",
        ):
            self.assertIn(name, FORBIDDEN_NAMES)

        # 3. validate_manifest and _install_requirements reject traversal / symlink in requirements
        bad_manifest = {
            "schemaVersion": 1,
            "id": "demoplugin",
            "name": "Demo",
            "version": "1.0.0",
            "pluginId": 1001,
            "port": 18888,
            "paths": {
                "releaseRoot": "/data/plugin/demoplugin",
                "uiKey": "demoplugin",
                "iconName": "demo.icon",
            },
            "service": "xiaomi-demo.service",
            "nginx": "xiaomi-demo.conf",
            "healthPath": "/healthz",
            "requirements": "runtime/../outside.txt",
            "registry": {},
        }
        with self.assertRaises(SignatureError):
            validate_manifest(bad_manifest)

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            minas = _create_fake_minas_checkout(work)
            cat_dir = work / "cat"
            build_catalog(
                minas_dir=minas,
                output_dir=cat_dir,
                signing_key=work / "keys" / "cat.pem",
                create_key=True,
                allow_unverified_source=True,
                plugin_ids=["devicemanager"],
            )
            fake_repo = work / "fake-repo"
            fake_repo.mkdir()
            (fake_repo / "gateway-proxy-token").write_text("secret-token", encoding="utf-8")
            with self.assertRaisesRegex(VerificationError, "forbidden file name"):
                verify_release_catalog(cat_dir, repo_root=fake_repo)

            nas_root = work / "nas-root"
            (nas_root / "data" / "plugin").mkdir(parents=True, exist_ok=True)
            inst = HubInstaller(cat_dir, cat_dir / "repository-public.pem", "u10001", root=nas_root, execute_system=False)

            # _install_requirements rejects symlinked requirements file
            stage = work / "stage-req"
            (stage / "runtime").mkdir(parents=True)
            outside_req = work / "outside-req.txt"
            outside_req.write_text("requests==2.32.0\n", encoding="utf-8")
            try:
                (stage / "runtime" / "requirements.txt").symlink_to(outside_req)
                can_symlink = True
            except OSError:
                can_symlink = False
            if can_symlink:
                with self.assertRaisesRegex(HubError, "Refusing symlink"):
                    inst._install_requirements(
                        stage,
                        {**bad_manifest, "requirements": "runtime/requirements.txt"},
                        work / "rel-out",
                    )

            # 4. install() prunes superseded releases after upgrade, and fresh-install rollback runs systemctl disable
            res1 = inst.install("devicemanager")
            self.assertTrue(res1["ok"])
            dm_releases = nas_root / "data" / "plugin" / "xiaomi-device-manager" / "releases"
            first_dirs = list(dm_releases.iterdir())
            self.assertEqual(len(first_dirs), 1)
            time.sleep(0.01)
            res2 = inst.install("devicemanager")
            self.assertTrue(res2["ok"])
            second_dirs = list(dm_releases.iterdir())
            self.assertEqual(len(second_dirs), 1)
            self.assertNotEqual(second_dirs[0].name, first_dirs[0].name)

            # Fresh install rollback disables units that were enabled before failure
            fresh_root = work / "fresh-nas-root"
            (fresh_root / "data" / "plugin").mkdir(parents=True, exist_ok=True)
            inst_fresh = HubInstaller(cat_dir, cat_dir / "repository-public.pem", "u10001", root=fresh_root, execute_system=True)
            cmds: list[list[str]] = []

            def fake_run_cmd(cmd: list[str]) -> None:
                cmds.append(list(cmd))
                if cmd[:2] == ["systemctl", "restart"]:
                    raise HubError("simulated start failure")

            with (
                patch.object(inst_fresh, "_unit_query", return_value=False),
                patch.object(inst_fresh, "_run_cmd", side_effect=fake_run_cmd),
                patch.object(inst_fresh, "_run_cmd_best_effort", side_effect=lambda c: cmds.append(list(c))),
            ):
                with self.assertRaises(HubError):
                    inst_fresh.install("devicemanager")
            self.assertIn(["systemctl", "disable", "xiaomi-device-manager.service"], cmds)
            self.assertIn(["systemctl", "disable", "xiaomi-plugin-hub-restore.service"], cmds)

    def test_installer_provisions_gateway_proxy_token_and_atomic_symlink(self) -> None:
        import os
        from hub.installer import _link_or_copy_dir
        from scripts.build_catalog import build_catalog
        from tests.test_motrix_adapter import _create_fake_minas_checkout

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            minas = _create_fake_minas_checkout(work)
            cat_dir = work / "cat"
            build_catalog(
                minas_dir=minas,
                output_dir=cat_dir,
                signing_key=work / "keys" / "cat.pem",
                create_key=True,
                allow_unverified_source=True,
                plugin_ids=["devicemanager"],
            )
            hub_rt_root = work / "rt-nas-root"
            hub_base = hub_rt_root / "data" / "plugin" / "plugin-hub"
            hub_base.mkdir(parents=True)
            (hub_base / "native-access.json").write_text('{"user_id":"u10001","allowed_users":["u10001"]}', encoding="utf-8")
            inst_rt = HubInstaller(cat_dir, cat_dir / "repository-public.pem", "u10001", root=hub_rt_root, execute_system=False)
            rel_created = inst_rt._deploy_hub_restore_runtime("op-test-1")
            tok_path = hub_base / "gateway-proxy-token"
            self.assertTrue(tok_path.is_file())
            self.assertGreaterEqual(len(tok_path.read_text(encoding="utf-8").strip()), 32)
            if os.name != "nt":
                self.assertEqual(tok_path.stat().st_mode & 0o777, 0o600)
            self.assertFalse(any(rel_created.rglob("__pycache__")))

            # Atomic _link_or_copy_dir leaves no temp symlink files behind
            target_a = work / "link-target-a"
            target_b = work / "link-target-b"
            target_a.mkdir()
            target_b.mkdir()
            link_slot = work / "slot" / "current"
            _link_or_copy_dir(target_a, link_slot)
            _link_or_copy_dir(target_b, link_slot)
            self.assertEqual([p.name for p in link_slot.parent.iterdir()], ["current"])

            # Symlinked gateway-proxy-token must fail closed
            tok_path.unlink()
            try:
                tok_path.symlink_to(work / "outside-secret")
                can_sym_tok = True
            except OSError:
                can_sym_tok = False
            if can_sym_tok:
                with self.assertRaisesRegex(HubError, "Refusing symlink gateway proxy token path"):
                    inst_rt._deploy_hub_restore_runtime("op-test-2")


    def test_installer_rollback_disables_preexisting_disabled_hub_restore_and_uninstall_rejects_symlink_releases(self) -> None:
        import shutil
        from scripts.build_catalog import build_catalog
        from tests.test_motrix_adapter import _create_fake_minas_checkout

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            minas = _create_fake_minas_checkout(work)
            cat_dir = work / "cat"
            build_catalog(
                minas_dir=minas,
                output_dir=cat_dir,
                signing_key=work / "keys" / "cat.pem",
                create_key=True,
                allow_unverified_source=True,
                plugin_ids=["devicemanager"],
            )

            # 1. Pre-existing disabled hub-restore unit must be disabled again if install rolls back
            rb_root = work / "rb-nas-root"
            unit_dir = rb_root / "etc" / "systemd" / "system"
            unit_dir.mkdir(parents=True, exist_ok=True)
            (unit_dir / "xiaomi-plugin-hub-restore.service").write_text("[Unit]\nDescription=old\n", encoding="utf-8")
            (rb_root / "data" / "plugin").mkdir(parents=True, exist_ok=True)
            inst_rb = HubInstaller(
                cat_dir,
                cat_dir / "repository-public.pem",
                "u10001",
                root=rb_root,
                execute_system=True,
            )
            cmds: list[list[str]] = []

            def fake_run_cmd(cmd: list[str]) -> None:
                cmds.append(list(cmd))
                if cmd[:2] == ["systemctl", "restart"]:
                    raise HubError("simulated restart failure")

            with (
                patch.object(inst_rb, "_unit_query", return_value=False),
                patch.object(inst_rb, "_run_cmd", side_effect=fake_run_cmd),
                patch.object(inst_rb, "_run_cmd_best_effort", side_effect=lambda c: cmds.append(list(c))),
            ):
                with self.assertRaises(HubError):
                    inst_rb.install("devicemanager")
            self.assertIn(["systemctl", "disable", "xiaomi-plugin-hub-restore.service"], cmds)

            # 2. uninstall() must refuse symlinked releases dir and preserve external symlink target
            un_root = work / "un-nas-root"
            (un_root / "data" / "plugin").mkdir(parents=True, exist_ok=True)
            inst_un = HubInstaller(
                cat_dir,
                cat_dir / "repository-public.pem",
                "u10001",
                root=un_root,
                execute_system=False,
            )
            self.assertTrue(inst_un.install("devicemanager")["ok"])
            dm_root = un_root / "data" / "plugin" / "xiaomi-device-manager"
            dm_releases = dm_root / "releases"
            rel_name = next(dm_releases.iterdir()).name
            external_dir = work / "external-user-data"
            (external_dir / rel_name).mkdir(parents=True)
            sentinel = external_dir / "important.txt"
            sentinel.write_text("keep-me", encoding="utf-8")
            shutil.rmtree(dm_releases)
            try:
                dm_releases.symlink_to(external_dir, target_is_directory=True)
                can_symlink = True
            except OSError:
                can_symlink = False
            if can_symlink:
                with self.assertRaisesRegex(HubError, "must not be a symlink"):
                    inst_un.uninstall("devicemanager")
                self.assertTrue(sentinel.is_file())
                self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep-me")


    def test_build_catalog_refuses_signing_key_inside_output_dir_and_preserves_non_catalog_files(self) -> None:
        from scripts.build_catalog import build_catalog
        from tests.test_motrix_adapter import _create_fake_minas_checkout

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            minas = _create_fake_minas_checkout(work)
            cat_dir = work / "cat"
            cat_dir.mkdir(parents=True, exist_ok=True)
            note_file = cat_dir / "README.txt"
            note_file.write_text("keep me", encoding="utf-8")
            in_dir_key = cat_dir / "signing.pem"
            in_dir_key.write_text("PRIVATE-KEY-PLACEHOLDER", encoding="utf-8")
            ext_key = work / "keys" / "cat.pem"

            # 1. Signing key inside output_dir MUST be rejected before touching anything
            with self.assertRaisesRegex(RuntimeError, "Signing private key must reside outside output_dir"):
                build_catalog(
                    minas_dir=minas,
                    output_dir=cat_dir,
                    signing_key=in_dir_key,
                    create_key=True,
                    allow_unverified_source=True,
                    plugin_ids=["devicemanager"],
                )
            self.assertEqual(in_dir_key.read_text(encoding="utf-8"), "PRIVATE-KEY-PLACEHOLDER")
            self.assertEqual(note_file.read_text(encoding="utf-8"), "keep me")

            # 2. Even with an external key, non-catalog files in output_dir MUST NOT be silently wiped
            in_dir_key.unlink()
            with self.assertRaisesRegex(RuntimeError, "non-catalog entries"):
                build_catalog(
                    minas_dir=minas,
                    output_dir=cat_dir,
                    signing_key=ext_key,
                    create_key=True,
                    allow_unverified_source=True,
                    plugin_ids=["devicemanager"],
                )
            self.assertEqual(note_file.read_text(encoding="utf-8"), "keep me")
            self.assertFalse((cat_dir / "catalog.json").exists())


    def test_build_catalog_rolls_back_on_keyboard_interrupt_and_recovers_orphaned_backup(self) -> None:
        import os
        from unittest.mock import patch
        from scripts.build_catalog import build_catalog
        from scripts.verify_release import verify_release_catalog
        from tests.test_motrix_adapter import _create_fake_minas_checkout

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            minas = _create_fake_minas_checkout(work)
            cat_dir = work / "cat"
            key_file = work / "keys" / "cat.pem"
            build_catalog(
                minas_dir=minas,
                output_dir=cat_dir,
                signing_key=key_file,
                create_key=True,
                allow_unverified_source=True,
                plugin_ids=["devicemanager"],
            )
            before_catalog = (cat_dir / "catalog.json").read_bytes()
            before_sig = (cat_dir / "catalog.json.sig").read_bytes()
            backup_dir = cat_dir.parent / f".{cat_dir.name}.catalog-backup"

            # 1. Simulate Ctrl+C (KeyboardInterrupt) right before staging_dir -> output_dir rename
            real_rename = os.rename
            rename_calls = 0

            def _interrupt_on_second_rename(src: object, dst: object) -> None:
                nonlocal rename_calls
                rename_calls += 1
                if rename_calls == 2:
                    raise KeyboardInterrupt("simulated Ctrl+C mid-swap")
                return real_rename(src, dst)

            with patch("scripts.build_catalog.os.rename", side_effect=_interrupt_on_second_rename):
                with self.assertRaises(KeyboardInterrupt):
                    build_catalog(
                        minas_dir=minas,
                        output_dir=cat_dir,
                        signing_key=key_file,
                        allow_unverified_source=True,
                        plugin_ids=["devicemanager", "dockerctl"],
                    )
            self.assertTrue(cat_dir.is_dir())
            self.assertFalse(backup_dir.exists())
            self.assertEqual((cat_dir / "catalog.json").read_bytes(), before_catalog)
            self.assertEqual((cat_dir / "catalog.json.sig").read_bytes(), before_sig)
            verify_release_catalog(cat_dir, repo_root=None)

            # 2. Simulate hard SIGKILL leaving only .catalog-backup behind -> next startup recovers output_dir
            real_rename(cat_dir, backup_dir)
            self.assertFalse(cat_dir.exists())
            self.assertTrue(backup_dir.is_dir())
            with self.assertRaisesRegex(RuntimeError, "pass --market-dir"):
                build_catalog(
                    minas_dir=minas,
                    output_dir=cat_dir,
                    signing_key=key_file,
                    allow_unverified_source=True,
                    plugin_ids=["webdav"],
                )
            self.assertTrue(cat_dir.is_dir())
            self.assertFalse(backup_dir.exists())
            self.assertEqual((cat_dir / "catalog.json").read_bytes(), before_catalog)
            verify_release_catalog(cat_dir, repo_root=None)


    def test_build_catalog_recovery_runs_before_upstream_precheck_and_protects_backup_against_empty_or_ambiguous_output(
        self,
    ) -> None:
        import os
        from scripts.build_catalog import build_catalog
        from scripts.verify_release import verify_release_catalog
        from tests.test_motrix_adapter import _create_fake_minas_checkout

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            minas = _create_fake_minas_checkout(work)
            cat_dir = work / "cat"
            key_file = work / "keys" / "cat.pem"
            build_catalog(
                minas_dir=minas,
                output_dir=cat_dir,
                signing_key=key_file,
                create_key=True,
                allow_unverified_source=True,
                plugin_ids=["devicemanager"],
            )
            before_catalog = (cat_dir / "catalog.json").read_bytes()
            before_sig = (cat_dir / "catalog.json.sig").read_bytes()
            backup_dir = cat_dir.parent / f".{cat_dir.name}.catalog-backup"

            # 1. SIGKILL leaves only .catalog-backup, and the next run fails upstream git pre-check
            #    (allow_unverified_source=False on non-git checkout) -> backup MUST STILL be restored first.
            os.rename(cat_dir, backup_dir)
            self.assertFalse(cat_dir.exists())
            with self.assertRaises(RuntimeError):
                build_catalog(
                    minas_dir=minas,
                    output_dir=cat_dir,
                    signing_key=key_file,
                    allow_unverified_source=False,
                    plugin_ids=["devicemanager"],
                )
            self.assertTrue(cat_dir.is_dir())
            self.assertFalse(backup_dir.exists())
            self.assertEqual((cat_dir / "catalog.json").read_bytes(), before_catalog)
            self.assertEqual((cat_dir / "catalog.json.sig").read_bytes(), before_sig)
            verify_release_catalog(cat_dir, repo_root=None)

            # 2. SIGKILL leaves .catalog-backup and an operator/script recreates an EMPTY output_dir ->
            #    recovery MUST restore the backup into output_dir rather than deleting the backup.
            os.rename(cat_dir, backup_dir)
            cat_dir.mkdir()
            with self.assertRaises(RuntimeError):
                build_catalog(
                    minas_dir=minas,
                    output_dir=cat_dir,
                    signing_key=key_file,
                    allow_unverified_source=False,
                    plugin_ids=["devicemanager"],
                )
            self.assertTrue(cat_dir.is_dir())
            self.assertFalse(backup_dir.exists())
            self.assertEqual((cat_dir / "catalog.json").read_bytes(), before_catalog)
            verify_release_catalog(cat_dir, repo_root=None)

            # 3. Ambiguous non-empty unverified output_dir alongside .catalog-backup ->
            #    MUST fail closed and preserve BOTH output_dir and .catalog-backup untouched.
            os.rename(cat_dir, backup_dir)
            cat_dir.mkdir()
            (cat_dir / "catalog.json").write_text('{"corrupt": true}', encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "Ambiguous catalog recovery state"):
                build_catalog(
                    minas_dir=minas,
                    output_dir=cat_dir,
                    signing_key=key_file,
                    allow_unverified_source=True,
                    plugin_ids=["devicemanager"],
                )
            self.assertTrue(backup_dir.is_dir())
            self.assertEqual((backup_dir / "catalog.json").read_bytes(), before_catalog)
            self.assertEqual((cat_dir / "catalog.json").read_text(encoding="utf-8"), '{"corrupt": true}')
            verify_release_catalog(backup_dir, repo_root=None)

            # 3b. Truncated SHA256SUMS.txt (only 1 line instead of all artifacts) alongside intact backup ->
            #     MUST NOT delete backup (even when upstream precheck would later fail).
            import shutil
            shutil.rmtree(cat_dir)
            shutil.copytree(backup_dir, cat_dir)
            sums_lines = (cat_dir / "SHA256SUMS.txt").read_text(encoding="ascii").splitlines()
            self.assertGreater(len(sums_lines), 1)
            (cat_dir / "SHA256SUMS.txt").write_text(sums_lines[0] + "\n", encoding="ascii")
            with self.assertRaisesRegex(RuntimeError, "Ambiguous catalog recovery state"):
                build_catalog(
                    minas_dir=minas,
                    output_dir=cat_dir,
                    signing_key=key_file,
                    allow_unverified_source=False,
                    plugin_ids=["devicemanager"],
                )
            self.assertTrue(backup_dir.is_dir())
            verify_release_catalog(backup_dir, repo_root=None)

            # 3c. Corrupted detached bundle .sig alongside intact backup (even if SHA256SUMS.txt matches it) ->
            #     MUST verify detached bundle signature and preserve backup untouched.
            shutil.rmtree(cat_dir)
            shutil.copytree(backup_dir, cat_dir)
            sig_files = list((cat_dir / "bundles").glob("*.sig"))
            self.assertEqual(len(sig_files), 1)
            sig_files[0].write_bytes(b"corrupted-detached-signature")
            from hub.signing import sha256_digest
            rewritten_sums = []
            for artifact in sorted(p for p in cat_dir.rglob("*") if p.is_file()):
                rel = artifact.relative_to(cat_dir).as_posix()
                if rel in ("SHA256SUMS.txt", "verification.json"):
                    continue
                rewritten_sums.append(f"{sha256_digest(artifact)}  {rel}\n")
            (cat_dir / "SHA256SUMS.txt").write_text("".join(rewritten_sums), encoding="ascii")
            with self.assertRaisesRegex(RuntimeError, "Ambiguous catalog recovery state"):
                build_catalog(
                    minas_dir=minas,
                    output_dir=cat_dir,
                    signing_key=key_file,
                    allow_unverified_source=True,
                    plugin_ids=["devicemanager"],
                )
            self.assertTrue(backup_dir.is_dir())
            verify_release_catalog(backup_dir, repo_root=None)

            # 4. Valid verified output_dir alongside leftover .catalog-backup (crash right after final rename) ->
            #    leftover backup IS safely cleaned up and build succeeds.
            shutil.rmtree(cat_dir)
            os.rename(backup_dir, cat_dir)
            shutil.copytree(cat_dir, backup_dir)
            build_catalog(
                minas_dir=minas,
                output_dir=cat_dir,
                signing_key=key_file,
                allow_unverified_source=True,
                plugin_ids=["devicemanager"],
            )
            self.assertTrue(cat_dir.is_dir())
            self.assertFalse(backup_dir.exists())
            verify_release_catalog(cat_dir, repo_root=None)

    def test_build_catalog_rejects_empty_explicit_plugins_and_verifies_staging_before_swap(self) -> None:
        from unittest.mock import patch
        from scripts.build_catalog import build_catalog, main as build_catalog_main
        from scripts.verify_release import VerificationError, verify_release_catalog
        from tests.test_motrix_adapter import _create_fake_minas_checkout

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            minas = _create_fake_minas_checkout(work)
            cat_dir = work / "cat"
            key_file = work / "keys" / "cat.pem"
            build_catalog(
                minas_dir=minas,
                output_dir=cat_dir,
                signing_key=key_file,
                create_key=True,
                allow_unverified_source=True,
                plugin_ids=["devicemanager"],
            )
            before_catalog = (cat_dir / "catalog.json").read_bytes()
            before_sums = (cat_dir / "SHA256SUMS.txt").read_bytes()
            backup_dir = cat_dir.parent / f".{cat_dir.name}.catalog-backup"

            # 1. Explicit CLI --plugins resolving to empty (" , " and "") must fail and preserve existing catalog
            for empty_arg in (" , ", ""):
                with self.assertRaisesRegex(RuntimeError, "empty list"):
                    build_catalog_main(
                        [
                            "--minas-dir",
                            str(minas),
                            "--output",
                            str(cat_dir),
                            "--signing-key",
                            str(key_file),
                            "--allow-unverified-source",
                            "--plugins",
                            empty_arg,
                        ]
                    )
                self.assertEqual((cat_dir / "catalog.json").read_bytes(), before_catalog)
                self.assertEqual((cat_dir / "SHA256SUMS.txt").read_bytes(), before_sums)
                self.assertFalse(backup_dir.exists())
                verify_release_catalog(cat_dir, repo_root=None)

            # 2. Direct API call with plugin_ids=[] or whitespace-only list also fails closed
            for bad_ids in ([], ["  ", ""]):
                with self.assertRaisesRegex(RuntimeError, "empty list"):
                    build_catalog(
                        minas_dir=minas,
                        output_dir=cat_dir,
                        signing_key=key_file,
                        allow_unverified_source=True,
                        plugin_ids=bad_ids,
                    )
                self.assertEqual((cat_dir / "catalog.json").read_bytes(), before_catalog)

            # 3. Failing staging integrity check before swap MUST preserve output_dir untouched
            with patch(
                "scripts.verify_release.verify_catalog_integrity",
                side_effect=VerificationError("simulated staging integrity failure"),
            ):
                with self.assertRaisesRegex(VerificationError, "simulated staging integrity failure"):
                    build_catalog(
                        minas_dir=minas,
                        output_dir=cat_dir,
                        signing_key=key_file,
                        allow_unverified_source=True,
                        plugin_ids=["devicemanager", "dockerctl"],
                    )
            self.assertEqual((cat_dir / "catalog.json").read_bytes(), before_catalog)
            self.assertEqual((cat_dir / "SHA256SUMS.txt").read_bytes(), before_sums)
            self.assertFalse(backup_dir.exists())
            verify_release_catalog(cat_dir, repo_root=None)

    def test_verify_catalog_integrity_rejects_nested_metadata_filenames_in_subdirs(self) -> None:
        import shutil
        from scripts.build_catalog import build_catalog
        from scripts.verify_release import VerificationError, verify_catalog_integrity, verify_release_catalog
        from tests.test_motrix_adapter import _create_fake_minas_checkout

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            minas = _create_fake_minas_checkout(work)
            cat_dir = work / "cat"
            key_file = work / "keys" / "cat.pem"
            build_catalog(
                minas_dir=minas,
                output_dir=cat_dir,
                signing_key=key_file,
                create_key=True,
                allow_unverified_source=True,
                plugin_ids=["devicemanager"],
            )
            backup_dir = cat_dir.parent / f".{cat_dir.name}.catalog-backup"

            # Root-level verification.json is allowed (created by verify_release_catalog)
            verify_release_catalog(cat_dir, repo_root=None)
            self.assertTrue((cat_dir / "verification.json").is_file())
            verify_catalog_integrity(cat_dir)

            # Nested verification.json or SHA256SUMS.txt inside subdirs MUST NOT be silently ignored
            for rogue_rel in ("bundles/verification.json", "icons/SHA256SUMS.txt"):
                rogue_path = cat_dir / rogue_rel
                rogue_path.write_text("stray", encoding="utf-8")
                try:
                    with self.assertRaisesRegex(VerificationError, "SHA256SUMS.txt file list mismatch"):
                        verify_catalog_integrity(cat_dir)
                    with self.assertRaisesRegex(VerificationError, "SHA256SUMS.txt file list mismatch"):
                        verify_release_catalog(cat_dir, repo_root=None)

                    # Crash recovery must also treat output_dir as unverified and preserve backup_dir
                    if backup_dir.exists():
                        shutil.rmtree(backup_dir)
                    shutil.copytree(cat_dir, backup_dir)
                    (backup_dir / rogue_rel).unlink()
                    with self.assertRaisesRegex(RuntimeError, "Ambiguous catalog recovery state"):
                        build_catalog(
                            minas_dir=minas,
                            output_dir=cat_dir,
                            signing_key=key_file,
                            allow_unverified_source=True,
                            plugin_ids=["devicemanager"],
                        )
                    self.assertTrue(backup_dir.is_dir())
                    verify_release_catalog(backup_dir, repo_root=None)
                finally:
                    rogue_path.unlink(missing_ok=True)
                    if backup_dir.exists():
                        shutil.rmtree(backup_dir)

    def test_clean_mode_uninstall_tiers_preserve_pool_containers_and_respect_plugin_paths(self) -> None:
        from scripts.build_catalog import build_catalog
        from tests.test_motrix_adapter import _create_fake_minas_checkout

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            minas = _create_fake_minas_checkout(work)
            cat_dir = work / "cat"
            build_catalog(
                minas_dir=minas,
                output_dir=cat_dir,
                signing_key=work / "keys" / "cat.pem",
                create_key=True,
                allow_unverified_source=True,
                plugin_ids=["devicemanager", "dockerctl", "motrix"],
            )
            nas_root = work / "nas-root"
            installer = HubInstaller(
                cat_dir,
                cat_dir / "repository-public.pem",
                "u10001",
                root=nas_root,
                execute_system=False,
            )

            # Sentinels that MUST NEVER be touched by any clean mode
            pool_file = nas_root / "nas/pool0/downloads/movie.mkv"
            docker_vol = nas_root / "data/docker/volumes/myvol/data.txt"
            official_state = nas_root / "data/plugin/baidupan/state/keep.txt"
            for sentinel, content in (
                (pool_file, "movie-bytes"),
                (docker_vol, "volume-data"),
                (official_state, "official-keep"),
            ):
                sentinel.parent.mkdir(parents=True, exist_ok=True)
                sentinel.write_text(content, encoding="utf-8")

            def _seed_dockerctl_dirs() -> tuple[Path, Path, Path]:
                state_f = nas_root / "data/backup/plugins/dockerctl/state/ui.json"
                comp_f = nas_root / "data/backup/plugins/dockerctl/compose/app/compose.yaml"
                bin_f = nas_root / "data/plugin/dockerctl/bin/docker-compose"
                for p, text in (
                    (state_f, '{"ok":true}\n'),
                    (comp_f, "services: {}\n"),
                    (bin_f, "#!/bin/sh\n"),
                ):
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text(text, encoding="utf-8")
                return state_f, comp_f, bin_f

            # 1. Default uninstall (clean_mode='none') keeps state, compose, bin, and sentinels
            installer.install("dockerctl")
            state_f, comp_f, bin_f = _seed_dockerctl_dirs()
            res_none = installer.uninstall("dockerctl")
            self.assertEqual(res_none["cleanMode"], "none")
            self.assertEqual(res_none["cleanedPaths"], [])
            self.assertTrue(state_f.is_file())
            self.assertTrue(comp_f.is_file())
            self.assertTrue(bin_f.is_file())

            # 2. Tier 1 ('config') removes dockerctl state but preserves compose & bin
            installer.install("dockerctl")
            res_cfg = installer.uninstall("dockerctl", clean_mode="config")
            self.assertEqual(res_cfg["cleanMode"], "config")
            self.assertEqual(res_cfg["cleanedPaths"], ["/data/backup/plugins/dockerctl/state"])
            self.assertFalse((nas_root / "data/backup/plugins/dockerctl/state").exists())
            self.assertTrue(comp_f.is_file())
            self.assertTrue(bin_f.is_file())

            # 3. Tier 2 ('all') removes dockerctl state, compose, and managed bin
            installer.install("dockerctl")
            state_f, comp_f, bin_f = _seed_dockerctl_dirs()
            res_all = installer.uninstall("dockerctl", clean_mode="all")
            self.assertEqual(res_all["cleanMode"], "all")
            self.assertEqual(
                res_all["cleanedPaths"],
                [
                    "/data/backup/plugins/dockerctl/state",
                    "/data/backup/plugins/dockerctl/compose",
                    "/data/plugin/dockerctl/bin",
                ],
            )
            self.assertFalse((nas_root / "data/backup/plugins/dockerctl/state").exists())
            self.assertFalse((nas_root / "data/backup/plugins/dockerctl/compose").exists())
            self.assertFalse((nas_root / "data/plugin/dockerctl/bin").exists())

            # 4. motrix clears state + engine-config under both config and all; qbittorrent target mapping matches
            installer.install("motrix")
            motrix_state = nas_root / "data/backup/plugins/motrix/state/tasks.json"
            motrix_eng = nas_root / "data/plugin/motrix/engine-config/aria2.conf"
            motrix_state.parent.mkdir(parents=True, exist_ok=True)
            motrix_eng.parent.mkdir(parents=True, exist_ok=True)
            motrix_state.write_text("[]", encoding="utf-8")
            motrix_eng.write_text("dir=/nas/pool0/downloads\n", encoding="utf-8")
            res_motrix = installer.uninstall("motrix", clean_mode="all")
            self.assertEqual(
                res_motrix["cleanedPaths"],
                ["/data/backup/plugins/motrix/state", "/data/plugin/motrix/engine-config"],
            )
            self.assertFalse((nas_root / "data/backup/plugins/motrix/state").exists())
            self.assertFalse((nas_root / "data/plugin/motrix/engine-config").exists())
            self.assertEqual(
                installer._resolve_clean_targets("qbittorrent", "config"),
                ["/data/backup/plugins/qbittorrent/state", "/data/plugin/qbittorrent/engine-config"],
            )

            # 5. devicemanager clears /data/plugin/xiaomi-device-manager/state
            installer.install("devicemanager")
            dm_state = nas_root / "data/plugin/xiaomi-device-manager/state/config.json"
            dm_state.parent.mkdir(parents=True, exist_ok=True)
            dm_state.write_text('{"fan":"auto"}', encoding="utf-8")
            res_dm = installer.uninstall("devicemanager", clean_mode="config")
            self.assertEqual(res_dm["cleanedPaths"], ["/data/plugin/xiaomi-device-manager/state"])
            self.assertFalse((nas_root / "data/plugin/xiaomi-device-manager/state").exists())

            # Sentinels remain intact across every cleanup tier
            self.assertEqual(pool_file.read_text(encoding="utf-8"), "movie-bytes")
            self.assertEqual(docker_vol.read_text(encoding="utf-8"), "volume-data")
            self.assertEqual(official_state.read_text(encoding="utf-8"), "official-keep")

    def test_clean_mode_install_and_rollback_restores_cleaned_config_on_failure(self) -> None:
        from scripts.build_catalog import build_catalog
        from tests.test_motrix_adapter import _create_fake_minas_checkout

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            minas = _create_fake_minas_checkout(work)
            cat_dir = work / "cat"
            build_catalog(
                minas_dir=minas,
                output_dir=cat_dir,
                signing_key=work / "keys" / "cat.pem",
                create_key=True,
                allow_unverified_source=True,
                plugin_ids=["dockerctl"],
            )
            nas_root = work / "nas-root"
            inst_offline = HubInstaller(
                cat_dir, cat_dir / "repository-public.pem", "u10001", root=nas_root, execute_system=False
            )
            inst_offline.install("dockerctl")

            prefs = nas_root / "data/backup/plugins/dockerctl/state/prefs.json"
            compose_f = nas_root / "data/backup/plugins/dockerctl/compose/app/compose.yaml"
            pool_f = nas_root / "nas/pool0/keep.bin"
            for p, text in (
                (prefs, '{"theme":"dark"}'),
                (compose_f, "services: {}\n"),
                (pool_f, "keep"),
            ):
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(text, encoding="utf-8")

            # Simulated failure during clean reinstall must stop old service first and restore cleaned state
            inst_sys = HubInstaller(
                cat_dir, cat_dir / "repository-public.pem", "u10001", root=nas_root, execute_system=True
            )
            cmds: list[list[str]] = []

            def fake_run_cmd(cmd: list[str]) -> None:
                cmds.append(list(cmd))
                if cmd[:2] == ["systemctl", "restart"]:
                    raise HubError("simulated restart failure")

            with (
                patch.object(inst_sys, "_unit_query", return_value=False),
                patch.object(inst_sys, "_run_cmd", side_effect=fake_run_cmd),
                patch.object(inst_sys, "_run_cmd_best_effort", side_effect=lambda c: cmds.append(list(c))),
            ):
                with self.assertRaisesRegex(HubError, "simulated restart failure"):
                    inst_sys.install("dockerctl", clean_mode="config")

            self.assertIn(["systemctl", "stop", "xiaomi-dockerctl.service"], cmds)
            self.assertLess(
                cmds.index(["systemctl", "stop", "xiaomi-dockerctl.service"]),
                cmds.index(["systemctl", "restart", "xiaomi-dockerctl.service"]),
            )
            self.assertEqual(prefs.read_text(encoding="utf-8"), '{"theme":"dark"}')
            self.assertEqual(compose_f.read_text(encoding="utf-8"), "services: {}\n")
            self.assertEqual(pool_f.read_text(encoding="utf-8"), "keep")

            # Successful clean reinstall wipes state while leaving compose and pool untouched
            res_ok = inst_offline.install("dockerctl", clean_mode="config")
            self.assertTrue(res_ok["ok"])
            self.assertEqual(res_ok["cleanMode"], "config")
            self.assertEqual(res_ok["cleanedPaths"], ["/data/backup/plugins/dockerctl/state"])
            self.assertFalse(prefs.exists())
            self.assertEqual(compose_f.read_text(encoding="utf-8"), "services: {}\n")
            self.assertEqual(pool_f.read_text(encoding="utf-8"), "keep")

    def test_verify_safe_clean_target_rejects_symlinks_and_unsafe_paths(self) -> None:
        import shutil
        from scripts.build_catalog import build_catalog
        from tests.test_motrix_adapter import _create_fake_minas_checkout

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            minas = _create_fake_minas_checkout(work)
            cat_dir = work / "cat"
            build_catalog(
                minas_dir=minas,
                output_dir=cat_dir,
                signing_key=work / "keys" / "cat.pem",
                create_key=True,
                allow_unverified_source=True,
                plugin_ids=["dockerctl"],
            )
            nas_root = work / "nas-root"
            installer = HubInstaller(
                cat_dir, cat_dir / "repository-public.pem", "u10001", root=nas_root, execute_system=False
            )
            installer.install("dockerctl")

            with self.assertRaisesRegex(HubError, "Invalid cleanMode"):
                installer.uninstall("dockerctl", clean_mode="bogus")
            with self.assertRaisesRegex(HubError, "Invalid cleanMode"):
                installer.install("dockerctl", clean_mode="bogus")

            for bad_posix in (
                "relative/path",
                "/data/plugin/dockerctl/../etc",
                "/nas/pool0/downloads",
                "/data/docker/volumes",
                "/data/plugin/",
                "/data/backup/plugins/",
                "/etc/passwd",
            ):
                with self.assertRaises(HubError):
                    installer._verify_safe_clean_target(bad_posix)

            # Deterministic symlink refusal check (always runs even on Windows without symlink privilege)
            target_state = nas_root / "data/backup/plugins/dockerctl/state"
            target_state.mkdir(parents=True, exist_ok=True)
            keep_file = target_state / "keep.json"
            keep_file.write_text("keep", encoding="utf-8")
            orig_is_symlink = Path.is_symlink

            def fake_is_symlink(path_self: Path) -> bool:
                if path_self == target_state:
                    return True
                return orig_is_symlink(path_self)

            with patch.object(Path, "is_symlink", autospec=True, side_effect=fake_is_symlink):
                with self.assertRaisesRegex(HubError, "Refusing symlink in clean target path"):
                    installer.uninstall("dockerctl", clean_mode="config")
            self.assertTrue(keep_file.is_file())

            # Real OS symlink check when environment permits creating symlinks
            external = work / "external-secret"
            external.mkdir(parents=True)
            (external / "secret.txt").write_text("untouched", encoding="utf-8")
            shutil.rmtree(target_state)
            try:
                target_state.symlink_to(external, target_is_directory=True)
                can_symlink = True
            except OSError:
                can_symlink = False
            if can_symlink:
                with self.assertRaisesRegex(HubError, "Refusing symlink in clean target path"):
                    installer.uninstall("dockerctl", clean_mode="config")
                self.assertEqual((external / "secret.txt").read_text(encoding="utf-8"), "untouched")

    def test_cli_and_http_api_clean_mode_contract(self) -> None:
        import contextlib
        import http.cookiejar
        import io
        import threading
        import urllib.error
        import urllib.request
        from hub import cli as hub_cli
        from hub.server import HubWebServer
        from scripts.build_catalog import build_catalog
        from tests.test_motrix_adapter import _create_fake_minas_checkout

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            minas = _create_fake_minas_checkout(work)
            cat_dir = work / "cat"
            build_catalog(
                minas_dir=minas,
                output_dir=cat_dir,
                signing_key=work / "keys" / "cat.pem",
                create_key=True,
                allow_unverified_source=True,
                plugin_ids=["dockerctl"],
            )
            pub_key = cat_dir / "repository-public.pem"

            # 1. CLI mutually exclusive --clean-config / --clean-all flags
            cli_root = work / "cli-nas-root"
            base_argv = [
                "--catalog-dir",
                str(cat_dir),
                "--public-key",
                str(pub_key),
                "--user-id",
                "u10001",
                "--root",
                str(cli_root),
                "--no-system",
            ]
            with self.assertRaises(SystemExit) as cm:
                hub_cli.main([*base_argv, "install", "dockerctl", "--clean-config", "--clean-all"])
            self.assertEqual(cm.exception.code, 2)

            def _seed_all(root_dir: Path) -> None:
                for rel in (
                    "data/backup/plugins/dockerctl/state/s.json",
                    "data/backup/plugins/dockerctl/compose/c.yaml",
                    "data/plugin/dockerctl/bin/docker-compose",
                ):
                    p = root_dir / rel
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text("x", encoding="utf-8")

            _seed_all(cli_root)
            buf_inst = io.StringIO()
            with contextlib.redirect_stdout(buf_inst):
                rc_inst = hub_cli.main([*base_argv, "install", "dockerctl", "--clean-config"])
            self.assertEqual(rc_inst, 0)
            cli_inst = json.loads(buf_inst.getvalue())
            self.assertEqual(cli_inst["cleanMode"], "config")
            self.assertEqual(cli_inst["cleanedPaths"], ["/data/backup/plugins/dockerctl/state"])
            self.assertTrue((cli_root / "data/backup/plugins/dockerctl/compose/c.yaml").is_file())

            _seed_all(cli_root)
            buf_uninst = io.StringIO()
            with contextlib.redirect_stdout(buf_uninst):
                rc_uninst = hub_cli.main([*base_argv, "uninstall", "dockerctl", "--clean-all"])
            self.assertEqual(rc_uninst, 0)
            cli_uninst = json.loads(buf_uninst.getvalue())
            self.assertEqual(cli_uninst["cleanMode"], "all")
            self.assertFalse((cli_root / "data/plugin/dockerctl/bin/docker-compose").exists())

            # 2. HTTP API strict validation + 409 CLEAN_CONFIRM_REQUIRED + 200 confirmed
            http_root = work / "http-nas-root"
            installer = HubInstaller(cat_dir, pub_key, "u10001", root=http_root, execute_system=False)
            srv = HubWebServer(
                ("127.0.0.1", 0),
                installer=installer,
                admin_secret="unit-test-secret-token-with-sufficient-length",
                dev=False,
                trusted_proxy=False,
            )
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                base_url = f"http://127.0.0.1:{srv.server_address[1]}"
                opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
                login_req = urllib.request.Request(
                    f"{base_url}/api/auth/login",
                    data=json.dumps(
                        {"userId": "u10001", "token": "unit-test-secret-token-with-sufficient-length"}
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with opener.open(login_req, timeout=5) as resp_login:
                    auth = json.loads(resp_login.read().decode("utf-8"))
                hdrs = {
                    "Content-Type": "application/json",
                    "X-Hub-Session": auth["sessionToken"],
                    "X-CSRF-Token": auth["csrfToken"],
                }

                def _post(path: str, payload: dict) -> tuple[int, dict]:
                    req = urllib.request.Request(
                        f"{base_url}{path}",
                        data=json.dumps(payload).encode("utf-8"),
                        headers=hdrs,
                        method="POST",
                    )
                    try:
                        with opener.open(req, timeout=5) as resp:
                            return resp.status, json.loads(resp.read().decode("utf-8"))
                    except urllib.error.HTTPError as exc:
                        body = json.loads(exc.read().decode("utf-8"))
                        code = exc.code
                        exc.close()
                        return code, body

                st, body = _post("/api/install", {"id": "dockerctl", "cleanMode": "config"})
                self.assertEqual((st, body.get("errorCode")), (409, "CLEAN_CONFIRM_REQUIRED"))

                st, body = _post("/api/uninstall", {"id": "dockerctl", "cleanMode": "all"})
                self.assertEqual((st, body.get("errorCode")), (409, "CLEAN_CONFIRM_REQUIRED"))

                for bad_payload in (
                    {"id": "dockerctl", "cleanMode": "bogus", "confirmClean": True},
                    {"id": "dockerctl", "cleanMode": "config", "confirmClean": "yes"},
                ):
                    st, body = _post("/api/uninstall", bad_payload)
                    self.assertEqual((st, body.get("errorCode")), (400, "INVALID_REQUEST"))

                _seed_all(http_root)
                st, body = _post("/api/install", {"id": "dockerctl", "cleanMode": "config", "confirmClean": True})
                self.assertEqual(st, 200)
                self.assertTrue(body["ok"])
                self.assertEqual(body["cleanMode"], "config")
                self.assertFalse((http_root / "data/backup/plugins/dockerctl/state").exists())
                self.assertTrue((http_root / "data/backup/plugins/dockerctl/compose/c.yaml").is_file())

                _seed_all(http_root)
                st, body = _post("/api/uninstall", {"id": "dockerctl", "cleanMode": "all", "confirmClean": True})
                self.assertEqual(st, 200)
                self.assertTrue(body["ok"])
                self.assertEqual(body["cleanMode"], "all")
                self.assertFalse((http_root / "data/backup/plugins/dockerctl/compose").exists())
                self.assertFalse((http_root / "data/plugin/dockerctl/bin").exists())
            finally:
                srv.shutdown()
                srv.server_close()

if __name__ == "__main__":
    unittest.main()

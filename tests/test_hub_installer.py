"""Core Hub installer lifecycle, upgrade/downgrade, data-version compatibility, and uninstall tests."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch

import hub.installer as installer_mod
from hub import cli as hub_cli
from hub.installer import (
    HubError,
    HubInstaller,
)
from hub.manifest import compare_semver, load_verified_catalog, validate_manifest
from hub.signing import (
    SignatureError,
    public_key_der_sha256,
)
from scripts.build_catalog import ALL_PLUGIN_IDS, build_plugin_bundle
from tests._helpers import (
    REPO_ROOT,
    build_sample_catalog,
    full_catalog_fixture,
    start_test_server,
)
from tests.helpers.hub_core_fixtures import seed_docker_clean_fixtures


class HubInstallerTest(unittest.TestCase):
    _full_catalog_dir: Path
    _full_pub_key: Path
    _signing_key: Path
    _seed_docker_clean_fixtures = staticmethod(seed_docker_clean_fixtures)

    @classmethod
    def setUpClass(cls) -> None:
        cls._full_catalog_dir, cls._full_pub_key, cls._signing_key = full_catalog_fixture()

    def test_loopback_health_ignores_inherited_http_proxy(self) -> None:
        hits: list[tuple[str, str]] = []

        def handler(name):
            class Stub(BaseHTTPRequestHandler):
                def do_GET(self):
                    hits.append((name, self.path))
                    self.send_response(200)
                    self.end_headers()

                def log_message(self, fmt, *args):
                    pass

            return Stub

        with tempfile.TemporaryDirectory() as tmp, \
                HTTPServer(("127.0.0.1", 0), handler("target")) as target, \
                HTTPServer(("127.0.0.1", 0), handler("proxy")) as proxy:
            start_test_server(target)
            start_test_server(proxy)
            try:
                inst = HubInstaller(self._full_catalog_dir, self._full_pub_key, "u10001",
                                    root=Path(tmp), execute_system=False)
                proxy_url = f"http://127.0.0.1:{proxy.server_port}"
                with patch.dict(os.environ, {"http_proxy": proxy_url, "no_proxy": ""}, clear=True), \
                        patch.object(urllib.request, "_opener", None):
                    inst._wait_health(f"http://127.0.0.1:{target.server_port}/healthz")
                self.assertEqual(hits, [("target", "/healthz")])
            finally:
                target.shutdown()
                proxy.shutdown()


    def test_all_plugins_install_coexist_catalog_status_boot_restore_and_uninstall(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            nas_root = work / "nas-root"
            reg_path = nas_root / "data/plugin/u10001.list"
            reg_path.parent.mkdir(parents=True, exist_ok=True)
            reg_path.write_text(
                json.dumps({
                    "baidupan": {"status": "running", "info": {"plugin": "baidupan", "name": "百度网盘", "id": 1, "port": "9000"}},
                    "xunlei": {"status": "running", "info": {"plugin": "xunlei", "name": "迅雷下载", "id": 2, "port": "9001"}},
                    "webdav": {"status": "running", "info": {"plugin": "webdav", "name": "WebDAV", "id": 11003, "version": "0.1.9", "port": "18120"}},
                }),
                encoding="utf-8",
            )
            persisted = [
                nas_root / "data/plugin/xiaomi-device-manager/state/history.json",
                nas_root / "data/backup/plugins/dockerctl/compose/p/docker-compose.yml",
                nas_root / "data/backup/plugins/pcbackup/state/jobs.json",
                nas_root / "data/backup/plugins/motrix/state/download-state.json",
                nas_root / "data/plugin/motrix/engine-config/operator-token",
                nas_root / "data/plugin/webdav/data/settings.json",
            ]
            for pf in persisted:
                pf.parent.mkdir(parents=True, exist_ok=True)
                pf.write_text('{"keep":true}\n', encoding="utf-8")

            inst = HubInstaller(self._full_catalog_dir, self._full_pub_key, user_id="u10001", root=nas_root, execute_system=False)
            for pid in ("devicemanager", "dockerctl", "pcbackup"):
                self.assertTrue(inst.install(pid)["ok"])
            dm_unit = (nas_root / "etc/systemd/system/xiaomi-device-manager.service").read_text(
                encoding="utf-8"
            )
            self.assertIn("Environment=XMHUB_LOG_DIR=/data/plugin/plugin-hub/logs", dm_unit)
            self.assertIn("Environment=XMHUB_LOG_SETTINGS_FILE=/data/plugin/plugin-hub/security/log-settings.json", dm_unit)

            with self.subTest("catalog_status_installed_and_update_states"):
                dk_st = json.loads((inst.state_dir / "dockerctl.json").read_text(encoding="utf-8"))
                dk_st["manifest"]["version"] = "0.9.0-hub.1"
                (inst.state_dir / "dockerctl.json").write_text(json.dumps(dk_st), encoding="utf-8")
                pcb_st = json.loads((inst.state_dir / "pcbackup.json").read_text(encoding="utf-8"))
                pcb_st["manifest"]["version"] = "2.0.0"
                (inst.state_dir / "pcbackup.json").write_text(json.dumps(pcb_st), encoding="utf-8")

                status = inst.catalog_status()
                self.assertEqual([c["id"] for c in status["categories"]], ["monitoring", "container", "backup", "download", "files", "media"])
                by_id = {p["id"]: p for p in status["packages"]}
                self.assertEqual(by_id["devicemanager"]["status"], "installed")
                self.assertEqual(by_id["dockerctl"]["status"], "update_available")
                self.assertEqual(by_id["pcbackup"]["status"], "installed")
                self.assertEqual(by_id["pcbackup"]["installedVersion"], "2.0.0")
                self.assertEqual(by_id["webdav"]["status"], "external")
                self.assertEqual(by_id["webdav"]["entryUrl"], "/plugin/10001/webdav/")
                with self.assertRaises(HubError) as ctx_ext_install:
                    inst.install("webdav")
                self.assertEqual((ctx_ext_install.exception.code, ctx_ext_install.exception.status_code), ("PLUGIN_RESOURCE_CONFLICT", 409))
                self.assertIn("webdav", inst.registry.load())
                self.assertEqual(by_id["motrix"]["status"], "not_installed")
                inst.registry.remove_plugin("devicemanager")
                self.assertEqual(next(p for p in inst.catalog_status()["packages"] if p["id"] == "devicemanager")["status"], "entry_missing")
            inst.install("devicemanager")
            inst.registry.remove_plugin("webdav")

            for pid in ALL_PLUGIN_IDS:
                if pid in ("devicemanager", "dockerctl", "pcbackup", "aliyundrivesync"):
                    continue
                self.assertTrue(inst.install(pid)["ok"])

            deployed_hub_cwd = nas_root / "data/plugin/plugin-hub/current"
            subprocess.run(
                [sys.executable, "-m", "hub.cli", "--catalog-dir", str(self._full_catalog_dir), "--public-key", str(self._full_pub_key), "--user-id", "u10001", "--root", str(nas_root), "--no-system", "install", "aliyundrivesync"],
                cwd=deployed_hub_cwd, capture_output=True, text=True, check=True,
            )
            restore_unit = (nas_root / "etc/systemd/system/xiaomi-plugin-hub-restore.service").read_text(encoding="utf-8")
            for svc in ("nginx.service", "xiaomi-dockerctl.service", "xiaomi-pcbackup.service", "motrix-web-proxy.service", "xiaomi-device-manager.service", "xiaomi-webdav.service", "xiaomi-qbittorrent.service", "xiaomi-115-sync.service", "xiaomi-aliyundrive-sync.service", "xiaomi-nvr.service"):
                self.assertIn(svc, restore_unit)
            restore_cron = (nas_root / "etc/cron.d/xiaomi-plugin-hub-restore").read_bytes()
            self.assertNotIn(b"\r\n", restore_cron)
            self.assertIn(b"HOME=/\n", restore_cron)
            self.assertIn(b"@reboot root /data/plugin/plugin-hub/boot-restore.sh", restore_cron)
            self.assertIn(b"--probe", restore_cron)
            self.assertIn("HOME=/\n", installer_mod.DEFAULT_HUB_BOOT_CRON_TEMPLATE)
            self.assertIn("@reboot root /data/plugin/plugin-hub/boot-restore.sh", installer_mod.DEFAULT_HUB_BOOT_CRON_TEMPLATE)
            self.assertEqual(
                (REPO_ROOT / "adapters/hub-restore/xiaomi-plugin-hub-restore.cron").read_bytes().decode("utf-8"),
                installer_mod.DEFAULT_HUB_BOOT_CRON_TEMPLATE,
            )
            self.assertEqual(
                (REPO_ROOT / "adapters/hub-restore/boot-restore.sh").read_bytes().decode("utf-8"),
                installer_mod.DEFAULT_HUB_BOOT_SCRIPT_TEMPLATE,
            )
            self.assertEqual(
                (REPO_ROOT / "adapters/hub-restore/50.xiaomi-plugin-hub").read_bytes().decode("utf-8"),
                installer_mod.DEFAULT_HUB_POOL_HOTPLUG_TEMPLATE,
            )
            deployed_hotplug = nas_root / "etc/syshotplug/pool/50.xiaomi-plugin-hub"
            self.assertTrue(deployed_hotplug.is_file())
            self.assertFalse(deployed_hotplug.is_symlink())
            self.assertNotIn(b"\r\n", deployed_hotplug.read_bytes())

            with self.subTest("hub_installer_preserves_hub_current_on_failure"):
                hub_current = nas_root / "data/plugin/plugin-hub/current"
                removed_paths: list[Path] = []
                orig_rm = installer_mod._remove_path
                with (
                    patch.object(installer_mod, "HUB_PACKAGE_DIR", hub_current / "hub"),
                    patch.object(installer_mod, "_remove_path", side_effect=lambda p: (removed_paths.append(p), orig_rm(p))[1]),
                    patch.object(inst, "_run_cmd", side_effect=HubError("nginx fail")),
                ):
                    with self.assertRaises(HubError):
                        inst.install("devicemanager")
                self.assertNotIn(hub_current, removed_paths)
                self.assertTrue((hub_current / "hub").is_dir())

            with self.subTest("reboot_restore_cli_restores_all"):
                shutil.rmtree(nas_root / "home/u10001/plugin")
                shutil.rmtree(nas_root / "data/plugin/www/u10001")
                reg_path.write_text(json.dumps({"baidupan": {"status": "running", "info": {"plugin": "baidupan", "id": 1, "port": "9000"}}}), encoding="utf-8")
                cli_res = subprocess.run(
                    [sys.executable, "-m", "hub.cli", "--catalog-dir", str(self._full_catalog_dir), "--public-key", str(self._full_pub_key), "--user-id", "u10001", "--root", str(nas_root), "--no-system", "restore"],
                    cwd=deployed_hub_cwd, capture_output=True, text=True, check=True,
                )
                self.assertEqual(json.loads(cli_res.stdout.strip())["restored"], sorted(ALL_PLUGIN_IDS))

            with self.subTest("uninstall_all_preserves_official_and_persisted"):
                for pid in ALL_PLUGIN_IDS:
                    inst.uninstall(pid)
                self.assertIn("baidupan", json.loads(reg_path.read_text(encoding="utf-8")))
                for pf in persisted:
                    self.assertTrue(pf.is_file(), f"Missing persisted file: {pf}")


    def test_115sync_offline_install_skips_pip_and_probes_unix_socket(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cmds_115: list[list[str]] = []
            inst_sys = HubInstaller(self._full_catalog_dir, self._full_pub_key, user_id="u10001", root=Path(tmp) / "nas-115", execute_system=True)
            with (
                patch("hub.installer.subprocess") as host_commands,
                patch("hub.installer.urllib.request.urlopen", side_effect=OSError("offline")),
                patch.object(inst_sys, "_run_cmd", side_effect=lambda c: cmds_115.append(c)),
                patch.object(inst_sys, "_unit_query", return_value=False),
                patch.object(inst_sys, "_wait_health", return_value=None),
                patch.object(inst_sys, "_wait_unix_socket_health") as probe,
            ):
                host_commands.run.return_value = subprocess.CompletedProcess(["pip", "--version"], 0, "pip 24.0", "")
                self.assertTrue(inst_sys.install("115sync")["ok"])
            self.assertEqual([c for c in cmds_115 if "pip" in c], [])
            probe.assert_called_once()


    def test_cloudsync_ledger_upgrade_blocks_snapshot_only_packages_with_retained_state(self) -> None:
        catalog = load_verified_catalog(self._full_catalog_dir, self._full_pub_key)
        for pid in ("115sync", "aliyundrivesync"):
            with self.subTest(plugin=pid), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                inst = HubInstaller(self._full_catalog_dir, self._full_pub_key, "u10001",
                                    root=root / "nas", execute_system=False)
                current = next(p for p in catalog["packages"] if p["id"] == pid)
                # Recreate the last pre-journal package's install contract with the same test signer.
                adapter = root / pid
                shutil.copytree(REPO_ROOT / "adapters" / pid, adapter)
                spec = adapter / "spec.json"
                legacy = json.loads(spec.read_bytes())
                legacy["version"] = "0.1.13"
                legacy.pop("dataVersion", None)
                legacy.pop("minDataVersion", None)
                spec.write_text(json.dumps(legacy), encoding="utf-8")
                previous = build_plugin_bundle(adapter, root / "old", self._signing_key)
                old_files = (root / "old" / previous["bundle"], root / "old" / previous["signature"])
                inst.install_artifact(*old_files, package_id=pid)
                account = inst.root / "data/backup/plugins" / pid / "state/accounts/demo"
                (account / "partials").mkdir(parents=True)
                checkpoint = account / "checkpoints.json"
                checkpoint.write_bytes(b'{"task":{"offsetBytes":3,"percent":30}}')
                self.assertTrue(inst.install(pid)["ok"])
                unit = inst.root / "etc/systemd/system" / legacy["service"]
                record = (inst.state_dir / f"{pid}.json").relative_to(inst.root)
                self.assertIn(f"--install-state /{record.as_posix()}", unit.read_text(encoding="utf-8"))
                self.assertEqual(json.loads(checkpoint.read_bytes())["task"]["offsetBytes"], 3)
                self.assertGreater(compare_semver(current["version"], previous["version"]), 0)
                self.assertEqual((current["minDataVersion"], current["dataVersion"]), (1, 2))

                journal = account / "partials/task-__ledger_journal__.upload-session.json"
                delta = b'{"ops":[["set","b",{"size":5}]]}\n'
                journal.write_bytes(delta)
                checkpoint.write_bytes(b'{"task":{"offsetBytes":8,"percent":80}}')
                with self.assertRaises(HubError) as online:
                    inst.install_artifact(*old_files, package_id=pid, channel="online")
                self.assertEqual(online.exception.code, "PLUGIN_DOWNGRADE")
                for installed in (True, False):
                    if not installed:
                        inst.uninstall(pid, clean_mode="none")
                    with self.assertRaises(HubError) as manual:
                        inst.install_artifact(*old_files, package_id=pid)
                    self.assertEqual(manual.exception.code, "PLUGIN_DATA_INCOMPATIBLE")
                    # Even a same-version rebuild without journal support must not bypass the watermark.
                    _, compat = inst.evaluate_install_compatibility(
                        {**previous, "version": current["version"]}, public_key_der_sha256(self._full_pub_key)
                    )
                    self.assertEqual(compat["status"], "incompatible_data_newer")
                    self.assertEqual(compat["storedDataVersion"], 2)
                self.assertTrue(inst.install(pid)["ok"])
                self.assertEqual(json.loads(checkpoint.read_bytes())["task"]["offsetBytes"], 8)
                self.assertEqual(journal.read_bytes(), delta)


    @unittest.skipUnless(os.name == "posix", "POSIX symlink fixture")
    def test_uninstall_and_restore_reject_altered_managed_parent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            nas_root=Path(tmp)/"nas"
            inst=HubInstaller(self._full_catalog_dir,self._full_pub_key,user_id="u10001",root=nas_root,execute_system=False)
            inst.install("dockerctl")
            state=json.loads((inst.state_dir/"dockerctl.json").read_text())
            ui_key=state["manifest"]["paths"]["uiKey"]
            src=nas_root/"home/u10001/plugin"/ui_key/"src"
            real=src.with_name("src-original")
            src.rename(real)
            fixture=nas_root/"fixture"
            (fixture/"ui").mkdir(parents=True)
            sentinel=fixture/"ui"/"keep.txt"
            sentinel.write_text("keep")
            src.symlink_to(fixture,target_is_directory=True)
            with self.assertRaisesRegex(HubError,"symlink in managed target parent"):
                inst.uninstall("dockerctl")
            self.assertTrue(sentinel.is_file())
            report=inst.restore_managed()
            self.assertFalse(report["ok"])
            self.assertTrue(sentinel.is_file())


    def test_corrupt_retained_version_with_data_refuses_install(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            nas_root=Path(tmp)/"nas"
            inst=HubInstaller(self._full_catalog_dir,self._full_pub_key,user_id="u10001",root=nas_root,execute_system=False)
            inst.install("dockerctl")
            config=nas_root/"data/backup/plugins/dockerctl/state/config.json"
            config.parent.mkdir(parents=True,exist_ok=True)
            config.write_text("{}")
            inst.uninstall("dockerctl",clean_mode="none")
            (inst.retained_dir/"dockerctl.json").write_text("{")
            with self.assertRaises(HubError) as err:
                inst.install("dockerctl")
            self.assertEqual(err.exception.code,"PLUGIN_DATA_INCOMPATIBLE")
            self.assertTrue(config.is_file())


    def test_half_uninstall_missing_inactive_unit_can_resume(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            nas_root=Path(tmp)/"nas"
            inst=HubInstaller(self._full_catalog_dir,self._full_pub_key,user_id="u10001",root=nas_root,execute_system=False)
            inst.install("dockerctl")
            unit=nas_root/"etc/systemd/system/xiaomi-dockerctl.service"
            unit.unlink()
            inst.execute_system=True
            with patch("hub.installer.subprocess.run",return_value=subprocess.CompletedProcess(["systemctl"],0,"LoadState=not-found\nActiveState=inactive\n","")),patch.object(inst,"_run_cmd") as cmd:
                self.assertTrue(inst.uninstall("dockerctl")["ok"])
                self.assertNotIn(["systemctl","disable","--now","xiaomi-dockerctl.service"],[c.args[0] for c in cmd.call_args_list])


    def test_install_rejects_hub_listener_port_without_optional_extension(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalog, key, _ = build_sample_catalog(root / "sample", port=18443)
            inst = HubInstaller(catalog, key, "u10001", root=root / "nas", execute_system=False)
            with self.assertRaises(HubError) as caught:
                inst.install("demoapp")
            self.assertEqual(caught.exception.code, "PLUGIN_RESOURCE_CONFLICT")
            self.assertNotIn("demoapp", inst.installed())


    def test_signed_artifact_downgrade_requires_uninstall_and_removes_old_packages(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            old_catalog, key, _ = build_sample_catalog(work / "old")
            new_catalog, _, _ = build_sample_catalog(
                work / "new", version="0.2.0", signing_key=work / "old/keys/test-signing.pem"
            )
            inst = HubInstaller(new_catalog, key, user_id="10001", root=work / "nas", execute_system=False)
            inst.install("demoapp")
            old = load_verified_catalog(old_catalog, key)["packages"][0]
            def install_old(**kwargs: Any) -> dict[str, Any]:
                return inst.install_artifact(
                    old_catalog / old["bundle"], old_catalog / old["signature"], package_id="demoapp", **kwargs
                )

            with self.assertRaises(HubError) as blocked:
                install_old()
            self.assertEqual(blocked.exception.code, "PLUGIN_DATA_INCOMPATIBLE")
            online_inst = HubInstaller(old_catalog, key, user_id="10001", root=work / "nas", execute_system=False)
            with self.assertRaises(HubError) as online_blocked:
                online_inst.install("demoapp")
            self.assertEqual(online_blocked.exception.code, "PLUGIN_DOWNGRADE")
            offline = inst.catalog_status(verified_catalog={"schemaVersion": 1, "packages": []})
            self.assertEqual(
                [(p["id"], p["status"], p["installedVersion"]) for p in offline["packages"]],
                [("demoapp", "installed", "0.2.0")],
            )
            unordered_catalog, _, _ = build_sample_catalog(
                work / "unordered", version="0.3.0-rc..1", signing_key=work / "old/keys/test-signing.pem"
            )
            unordered = HubInstaller(unordered_catalog, key, user_id="10001", root=work / "nas", execute_system=False)
            package = unordered.catalog_status()["packages"][0]
            self.assertEqual((package["version"], package["status"]), ("0.3.0-rc..1", "installed"))
            self.assertTrue(package["entryUrl"])
            with self.assertRaisesRegex(HubError, "Invalid manifest version"):
                unordered.install("demoapp")
            self.assertEqual(inst.installed()["demoapp"], "0.2.0")
            legacy_catalog = inst.hub_root / "catalog"
            shutil.copytree(old_catalog, legacy_catalog)
            inst.uninstall("demoapp")
            self.assertFalse((legacy_catalog / old["bundle"]).exists())
            self.assertFalse((legacy_catalog / old["signature"]).exists())
            self.assertTrue((legacy_catalog / "catalog.json").exists())
            self.assertEqual(install_old()["version"], "0.1.0")


    def test_data_version_manifest_validation_and_compatibility_lifecycle(self) -> None:
        base_manifest = {
            "schemaVersion": 1,
            "id": "demoapp",
            "name": "示例插件",
            "version": "1.0.0",
            "pluginId": 12001,
            "port": 19001,
            "paths": {"releaseRoot": "/data/plugin/demoapp", "uiKey": "demoapp", "iconName": "demoapp.icon"},
            "service": "xiaomi-demoapp.service",
            "nginx": "xiaomi-demoapp.conf",
            "healthPath": "/healthz",
            "registry": {"frontend": {"title": "示例插件", "type": "url", "sortid": 12001}},
        }
        with self.subTest("manifest_data_version_validation"):
            self.assertEqual(validate_manifest({**base_manifest, "dataVersion": 2, "minDataVersion": 1})["dataVersion"], 2)
            for bad_fields in (
                {"minDataVersion": 1},
                {"dataVersion": 0},
                {"dataVersion": -1},
                {"dataVersion": True},
                {"dataVersion": "2"},
                {"dataVersion": 2, "minDataVersion": 3},
                {"dataVersion": 2, "minDataVersion": 0},
                {"dataVersion": 2, "minDataVersion": False},
            ):
                with self.assertRaises(SignatureError, msg=str(bad_fields)):
                    validate_manifest({**base_manifest, **bad_fields})
            ext_meta = {
                "entry": {"type": "unix-http"},
                "extension": {
                    "author": "Dev",
                    "source": "https://github.com/example/demoapp",
                    "license": "GPL-3.0-only",
                    "minHubVersion": "1.3.3",
                    "architecture": "any",
                },
            }
            with self.assertRaises(SignatureError):
                validate_manifest({**base_manifest, **ext_meta, "dataVersion": 1})
            ext_meta["extension"] = {**ext_meta["extension"], "minHubVersion": "1.3.4"}
            self.assertEqual(validate_manifest({**base_manifest, **ext_meta, "dataVersion": 1})["dataVersion"], 1)

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            key = work / "keys/test-signing.pem"
            cat_legacy, pub, _ = build_sample_catalog(work / "legacy", version="0.1.0", signing_key=key)
            cat_v1, _, _ = build_sample_catalog(work / "v1", version="1.0.0", signing_key=key, data_version=1)
            cat_v1_patch, _, _ = build_sample_catalog(work / "v1_patch", version="1.1.0", signing_key=key, data_version=1)
            cat_v2, _, _ = build_sample_catalog(work / "v2", version="2.0.0", signing_key=key, data_version=2, min_data_version=1)
            cat_v3_min2, _, _ = build_sample_catalog(work / "v3", version="3.0.0", signing_key=key, data_version=3, min_data_version=2)

            def bundle_sig(cat: Path) -> tuple[Path, Path]:
                pkg = load_verified_catalog(cat, pub)["packages"][0]
                return cat / pkg["bundle"], cat / pkg["signature"]

            nas = work / "nas"
            inst = HubInstaller(cat_v1, pub, "u10001", root=nas, execute_system=False)

            with self.subTest("upgrade_legacy_to_explicit_and_compatible_one_step_downgrade"):
                inst.install("demoapp")  # 1.0.0 dv=1
                inst.install_artifact(*bundle_sig(cat_v1_patch), package_id="demoapp")  # 1.1.0 dv=1
                state_file = nas / "data/backup/plugins/demoapp/state/settings.json"
                state_file.parent.mkdir(parents=True, exist_ok=True)
                state_file.write_text('{"keep":true}', encoding="utf-8")

                # Online channel strictly rejects SemVer downgrade even when dataVersion matches.
                with self.assertRaises(HubError) as online_dg:
                    HubInstaller(cat_v1, pub, "u10001", root=nas, execute_system=False).install("demoapp")
                self.assertEqual(online_dg.exception.code, "PLUGIN_DOWNGRADE")

                # Manual channel allows one-step downgrade preserving data when dataVersion matches.
                res = inst.install_artifact(*bundle_sig(cat_v1), package_id="demoapp")
                self.assertEqual((res["version"], inst.installed()["demoapp"]), ("1.0.0", "1.0.0"))
                self.assertEqual(state_file.read_text(encoding="utf-8"), '{"keep":true}')

                # Uninstalling keeping data preserves highestVersion=1.1.0, dv=1; upgrading to 2.0.0 works.
                inst.uninstall("demoapp")
                retained = [p for p in inst.catalog_status(verified_catalog={"schemaVersion": 1, "packages": []})["packages"] if p["id"] == "demoapp"]
                self.assertEqual((retained[0]["retainedOnly"], retained[0]["storedDataVersion"]), (True, 1))
                inst.install_artifact(*bundle_sig(cat_v2), package_id="demoapp")  # 2.0.0 dv=2
                self.assertEqual(inst.plugin_info("demoapp")["storedDataVersion"], 2)

            with self.subTest("cross_data_version_blocked_and_developer_force_preserves_high_watermark"):
                # Direct downgrade dv=2 -> dv=1 blocked
                with self.assertRaises(HubError) as blocked_inst:
                    inst.install_artifact(*bundle_sig(cat_v1), package_id="demoapp")
                self.assertEqual(blocked_inst.exception.code, "PLUGIN_DATA_INCOMPATIBLE")

                # Keep-data uninstall preserves dv=2 watermark and still blocks dv=1 install
                inst.uninstall("demoapp")
                with self.assertRaises(HubError) as blocked_uninst:
                    inst.install_artifact(*bundle_sig(cat_v1), package_id="demoapp")
                self.assertEqual(blocked_uninst.exception.code, "PLUGIN_DATA_INCOMPATIBLE")

                # Developer force bypass allowed only with developer_mode=True, keeps watermark at 2
                with self.assertRaises(HubError) as denied_force:
                    inst.install_artifact(*bundle_sig(cat_v1), package_id="demoapp", developer_mode=False, force_data_incompatible=True)
                self.assertEqual(denied_force.exception.code, "DEVELOPER_MODE_REQUIRED")
                inst.install_artifact(*bundle_sig(cat_v1), package_id="demoapp", developer_mode=True, force_data_incompatible=True)
                self.assertEqual(inst.installed()["demoapp"], "1.0.0")
                self.assertEqual(inst.plugin_info("demoapp")["storedDataVersion"], 2)

            with self.subTest("external_plugin_two_tier_cleanup_and_forward_min_data_version"):
                # Clean all resets external plugin watermark (state + data)
                inst.uninstall("demoapp", clean_mode="none")
                state_f = nas / "data/backup/plugins/demoapp/state/cfg.json"
                data_f = nas / "data/backup/plugins/demoapp/data/records.db"
                state_f.parent.mkdir(parents=True, exist_ok=True)
                data_f.parent.mkdir(parents=True, exist_ok=True)
                state_f.write_text("{}", encoding="utf-8")
                data_f.write_bytes(b"db")

                # Cleaning only tier-1 config while data/ has content does NOT reset external watermark
                res_c1 = inst.clean_uninstalled_data("demoapp", clean_mode="config")
                self.assertEqual(res_c1["cleanedPaths"], ["/data/backup/plugins/demoapp/state"])
                self.assertEqual(res_c1["residualData"]["storedDataVersion"], 2)
                self.assertEqual(res_c1["residualData"]["requiredCleanModeForReset"], "all")
                with self.assertRaises(HubError) as still_blocked:
                    inst.install_artifact(*bundle_sig(cat_v1), package_id="demoapp")
                self.assertEqual(still_blocked.exception.code, "PLUGIN_DATA_INCOMPATIBLE")

                # Cleaning tier-2 resets watermark and removes retained-only card
                res_c2 = inst.clean_uninstalled_data("demoapp", clean_mode="all")
                self.assertEqual(res_c2["cleanedPaths"], ["/data/backup/plugins/demoapp/data"])
                self.assertIsNone(res_c2["residualData"]["storedDataVersion"])
                self.assertEqual(inst.catalog_status(verified_catalog={"schemaVersion": 1, "packages": []})["packages"], [])

                # Now 1.0.0 installs cleanly, and jumping 1.0.0 (dv=1) -> 3.0.0 (minDataVersion=2) is blocked
                inst.install_artifact(*bundle_sig(cat_v1), package_id="demoapp")
                demo_state_dir = nas / "data/backup/plugins/demoapp/state"
                demo_state_dir.mkdir(parents=True, exist_ok=True)
                (demo_state_dir / "v1.json").write_text("{}", encoding="utf-8")
                with self.assertRaises(HubError) as too_old:
                    inst.install_artifact(*bundle_sig(cat_v3_min2), package_id="demoapp")
                self.assertEqual(too_old.exception.code, "PLUGIN_DATA_INCOMPATIBLE")

                # Clean-install unlocks jumping to 3.0.0, and deleting files via SSH clears stale watermark
                inst.install_artifact(*bundle_sig(cat_v3_min2), package_id="demoapp", clean_mode="config")
                self.assertEqual(inst.installed()["demoapp"], "3.0.0")
                demo_state_dir.mkdir(parents=True, exist_ok=True)
                (demo_state_dir / "v3.json").write_text("{}", encoding="utf-8")
                inst.uninstall("demoapp")
                shutil.rmtree(demo_state_dir)
                self.assertEqual(inst.install_artifact(*bundle_sig(cat_legacy), package_id="demoapp")["version"], "0.1.0")

            with self.subTest("dockerctl_config_clean_resets_watermark_leaving_tier2_and_uninstalled_info"):
                dk_inst = HubInstaller(self._full_catalog_dir, self._full_pub_key, "u10001", root=work / "nas-dk", execute_system=False)
                dk_info_before = dk_inst.plugin_info("dockerctl")
                self.assertFalse(dk_info_before["managed"])
                self.assertIsNone(dk_info_before["storage"])
                self.assertFalse(dk_info_before["residualData"]["present"])

                dk_inst.install("dockerctl")
                self._seed_docker_clean_fixtures(work / "nas-dk")
                dk_inst.uninstall("dockerctl", clean_mode="none")
                dk_pkg_after_keep = next(p for p in dk_inst.catalog_status()["packages"] if p["id"] == "dockerctl")
                self.assertEqual(dk_pkg_after_keep["status"], "not_installed")
                self.assertTrue(dk_pkg_after_keep["marketPackageAvailable"])
                self.assertFalse(dk_pkg_after_keep["retainedOnly"])
                self.assertTrue(dk_pkg_after_keep["residualData"]["present"])
                self.assertFalse(dk_inst.plugin_info("dockerctl")["retainedOnly"])

                dk_inst.install("dockerctl")
                self.assertEqual(
                    (work / "nas-dk/data/backup/plugins/dockerctl/state/ui.json").read_text(encoding="utf-8"),
                    '{"theme":"dark"}',
                )

                dk_inst.uninstall("dockerctl", clean_mode="config")
                dk_info_after = dk_inst.plugin_info("dockerctl")
                self.assertTrue(dk_info_after["residualData"]["present"])
                self.assertFalse(dk_info_after["residualData"]["hasConfig"])
                self.assertTrue(dk_info_after["residualData"]["hasAllOnly"])
                self.assertIsNone(dk_info_after["storedDataVersion"])
                self.assertGreater(dk_info_after["storage"]["dataBytes"], 0)
                self.assertEqual(
                    hub_cli.main(["--user-id", "u10001", "--root", str(work / "nas-dk"), "--no-system", "clean-data", "dockerctl", "--clean-all"]),
                    0,
                )
                self.assertFalse(dk_inst.plugin_info("dockerctl")["residualData"]["present"])


    def test_uninstall_rejects_invalid_ids_manifest_mismatch_and_symlink_targets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            nas_root = work / "nas-root"
            inst = HubInstaller(self._full_catalog_dir, self._full_pub_key, user_id="u10001", root=nas_root, execute_system=False)
            inst.install("devicemanager")
            dm_rel = nas_root / "data/plugin/xiaomi-device-manager/releases"
            rel1 = list(dm_rel.iterdir())
            time.sleep(0.01)
            inst.install("devicemanager")
            rel2 = list(dm_rel.iterdir())
            self.assertEqual(len(rel2), 1)
            self.assertNotEqual(rel1[0].name, rel2[0].name)

            with self.subTest("invalid_ids_and_manifest_id_mismatch_rejected"):
                for bad_id in ("../escape", "demo/app", "", "DEMOAPP"):
                    with self.assertRaises(HubError):
                        inst.uninstall(bad_id)

                demo_state = json.loads((inst.state_dir / "devicemanager.json").read_text(encoding="utf-8"))
                (inst.state_dir / "otherapp.json").write_text(json.dumps(demo_state), encoding="utf-8")
                with self.assertRaisesRegex(HubError, "manifest id mismatch"):
                    inst.uninstall("otherapp")

            with self.subTest("symlink_release_dir_and_state_file_fail_closed"):
                try:
                    ext = work / "ext-rel"
                    (ext / rel2[0].name).mkdir(parents=True)
                    (ext / "keep.txt").write_text("keep", encoding="utf-8")
                    shutil.rmtree(dm_rel)
                    dm_rel.symlink_to(ext, target_is_directory=True)
                    sym_state = inst.state_dir / "symapp.json"
                    sym_state.symlink_to(inst.state_dir / "devicemanager.json")
                    can_symlink = True
                except OSError:
                    can_symlink = False
                if can_symlink:
                    with self.assertRaisesRegex(HubError, "must not be a symlink"):
                        inst.uninstall("devicemanager")
                    with self.assertRaisesRegex(HubError, "not managed by Plugin Hub"):
                        inst.uninstall("symapp")
                    self.assertEqual((work / "ext-rel/keep.txt").read_text(encoding="utf-8"), "keep")



if __name__ == "__main__":
    unittest.main()

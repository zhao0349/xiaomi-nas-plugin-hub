"""Consolidated Hub installer, signing, registry, catalog packaging, and cleanup tests."""

from __future__ import annotations

import contextlib
import errno
import http.cookiejar
import io
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch

import hub.installer as installer_mod
from hub import cli as hub_cli
from hub.installer import (
    DEFAULT_HUB_RESTORE_TEMPLATE,
    HUB_RESTORE_TEMPLATE_PATH,
    HubError,
    HubInstaller,
    _link_or_copy_dir,
)
from hub.manifest import compare_semver, load_verified_catalog, validate_manifest
from hub.registry import RegistryCoordinator, RegistryError
from hub.server import HubWebServer
from hub.signing import (
    SignatureError,
    ensure_signing_key,
    public_key_der_sha256,
    sha256_digest,
    validate_rel_posix_path,
    extract_verified_bundle,
)
from scripts.build_catalog import ALL_PLUGIN_IDS, build_catalog, build_plugin_bundle, main as build_catalog_cli
from scripts import verify_release
from scripts.verify_release import VerificationError, verify_release_catalog
from tests._helpers import (
    full_catalog_fixture,
    start_test_server,
    REPO_ROOT,
    build_sample_catalog,
    json_request,
)

STANDALONE_WORKBENCH_PLUGIN_IDS = (
    "songloft",
    "nvr",
    "dockerctl",
    "pcbackup",
    "webdav",
    "qbittorrent",
    "motrix",
    "115sync",
    "aliyundrivesync",
    "micloudbackup",
)


class HubInstallerTest(unittest.TestCase):
    _full_catalog_dir: Path
    _full_pub_key: Path
    _signing_key: Path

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

    def test_catalog_signature_tamper_and_bundle_zip_slip_guards(self) -> None:
        with self.subTest("zip_slip_path_validation"):
            for bad_member in (
                r"..\..\evil.txt",
                r"sub\..\..\evil.txt",
                "C:evil.txt",
                "C:/evil.txt",
                "dir/file\x00.txt",
                "dir/file\n.txt",
                "/etc/passwd",
                "../escape.txt",
                "",
            ):
                with self.assertRaises(SignatureError, msg=bad_member):
                    validate_rel_posix_path(bad_member)
            self.assertEqual(validate_rel_posix_path("runtime/server.py").as_posix(), "runtime/server.py")

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            with self.subTest("detached_ed25519_tamper_detection"):
                cat_dir, pub_key, _ = build_sample_catalog(work)
                loaded = load_verified_catalog(cat_dir, pub_key)
                self.assertEqual(loaded["packages"][0]["id"], "demoapp")

                (cat_dir / "catalog.json").write_text(
                    (cat_dir / "catalog.json").read_text(encoding="utf-8").replace("0.1.0", "9.9.9"),
                    encoding="utf-8",
                )
                with self.assertRaises(SignatureError):
                    load_verified_catalog(cat_dir, pub_key)

            with self.subTest("forged_zip_bomb_and_posix_mode_extraction"):
                bomb_zip = work / "forged.zip"
                payload = b"A" * 16384
                with zipfile.ZipFile(bomb_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
                    zf.writestr("runtime/data.bin", payload)
                raw = bytearray(bomb_zip.read_bytes())
                orig_le = struct.pack("<I", len(payload))
                self.assertEqual(raw.count(orig_le), 2)
                bomb_zip.write_bytes(bytes(raw).replace(orig_le, struct.pack("<I", 10)))
                for max_b in (4096, 32768):
                    with self.assertRaises(SignatureError):
                        extract_verified_bundle(bomb_zip, work / f"stage-{max_b}", max_expanded_bytes=max_b)

                ok_zip = work / "ok.zip"
                with zipfile.ZipFile(ok_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                    zi = zipfile.ZipInfo("runtime/run.sh")
                    zi.external_attr = (0o100777 & 0xFFFF) << 16
                    zf.writestr(zi, b"#!/bin/sh\necho ok\n")
                    zi_doc = zipfile.ZipInfo("runtime/readme.txt")
                    zi_doc.external_attr = (0o100666 & 0xFFFF) << 16
                    zf.writestr(zi_doc, b"readme\n")
                stage_ok = work / "stage-ok"
                extract_verified_bundle(ok_zip, stage_ok, max_expanded_bytes=4096)
                if os.name != "nt":
                    self.assertEqual(os.stat(stage_ok / "runtime/run.sh").st_mode & 0o777, 0o755)
                    self.assertEqual(os.stat(stage_ok / "runtime/readme.txt").st_mode & 0o777, 0o644)

    def test_registry_coordination_conflicts_symlinks_and_concurrent_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            nas_root = work / "nas-root"
            reg_path = nas_root / "data/plugin/u10001.list"
            reg_path.parent.mkdir(parents=True, exist_ok=True)
            reg_path.write_text(
                json.dumps({"baidupan": {"status": "running", "info": {"plugin": "baidupan", "id": 1, "version": "2.0.0", "port": "9000"}}}),
                encoding="utf-8",
            )
            coord = RegistryCoordinator(reg_path, nas_root / "run/lock/test.lock")
            data = coord.load()
            with patch("hub.registry.atomic_write_json") as write_registry:
                self.assertFalse(coord.remove_plugin("missing"))
                self.assertFalse(coord.remove_plugin("baidupan", expected_id=19000))
                write_registry.assert_not_called()

            with self.subTest("conflicts_and_symlink_guards"):
                for bad_manifest in (
                    {"id": "x1", "pluginId": 1, "port": 19999},
                    {"id": "x2", "pluginId": 12999, "port": 9000},
                ):
                    with self.assertRaises(RegistryError):
                        coord.check_conflicts(data, bad_manifest["id"], bad_manifest["pluginId"], bad_manifest["port"])

                target_f = work / "outside.txt"
                target_f.write_text("secret", encoding="utf-8")
                try:
                    (work / "sym.lock").symlink_to(target_f)
                    (work / "sym.list").symlink_to(target_f)
                    can_symlink = True
                except OSError:
                    can_symlink = False
                if can_symlink:
                    with self.assertRaises(RegistryError):
                        RegistryCoordinator(work / "real.list", work / "sym.lock").load()
                    with self.assertRaises(RegistryError):
                        RegistryCoordinator(work / "sym.list", work / "real.lock").restore_plugin_entry("demoapp", None, expected=None)

            with self.subTest("concurrent_writer_preserved_on_failed_install_and_upgrade"):
                cat_dir, pub_key, _ = build_sample_catalog(work, version="0.1.0")
                inst = HubInstaller(cat_dir, pub_key, user_id="10001", root=nas_root, execute_system=False)

                def _concurrent_nginx_fail(cmd: list[str]) -> None:
                    if cmd == ["nginx", "-t"]:
                        inst.registry.publish_plugin({"id": "otherapp", "name": "并发插件", "version": "1.0", "pluginId": 13001, "port": 19301, "registry": {}}, "u10001", remove=False, expected=None)
                        raise HubError("nginx -t failed")

                with patch.object(inst, "_run_cmd", side_effect=_concurrent_nginx_fail):
                    with self.assertRaises(HubError):
                        inst.install("demoapp")
                reg_fail = json.loads(reg_path.read_text(encoding="utf-8"))
                self.assertIn("baidupan", reg_fail)
                self.assertIn("otherapp", reg_fail)
                self.assertNotIn("demoapp", reg_fail)

                inst.install("demoapp")
                cat_v2, pub_v2, _ = build_sample_catalog(work / "v2", version="0.2.0")
                inst_v2 = HubInstaller(cat_v2, pub_v2, user_id="10001", root=nas_root, execute_system=False)
                with patch("hub.installer.atomic_write_json", side_effect=OSError("disk full")):
                    with self.assertRaises(HubError):
                        inst_v2.install("demoapp")
                self.assertEqual(json.loads(reg_path.read_text(encoding="utf-8"))["demoapp"]["info"]["version"], "0.1.0")

    def test_failed_publication_preserves_same_key_firmware_changes(self) -> None:
        for community, insertion in ((True, "before"), (False, "after"), (True, "after")):
            with self.subTest(community=community, insertion=insertion), tempfile.TemporaryDirectory() as tmp:
                work = Path(tmp)
                cat, key, _ = build_sample_catalog(work)
                inst = HubInstaller(cat, key, "u10001", root=work / "nas", execute_system=False)
                inst.install("demoapp")
                reg = inst.registry.registry_path
                if community:
                    (inst.hub_root / "native-access.json").write_text("{}")
                foreign = {"info": {"id": 12, "system": "YES"}, "name": "firmware"}
                def firmware_write():
                    records = inst.registry.load()
                    records["demoapp"] = foreign
                    reg.write_text(json.dumps(records))
                def fail_record(*args, **kwargs):
                    if insertion == "after":
                        firmware_write()
                    raise OSError("retained record write failed")
                publish = inst.registry.publish_plugin
                def publish_with_race(*args, **kwargs):
                    if insertion == "before":
                        firmware_write()
                    return publish(*args, **kwargs)
                with (patch.object(inst.registry, "publish_plugin", side_effect=publish_with_race),
                      patch.object(inst, "_write_retained_record", side_effect=fail_record)):
                    with self.assertRaisesRegex(HubError, "retained record write failed"):
                        inst.install("demoapp")
                self.assertEqual(inst.registry.load()["demoapp"], foreign)
                for record in ({"system": True, "info": {"id": 12}}, {"info": {"id": 12, "system": "YES"}}):
                    reg.write_text(json.dumps({"demoapp": record}))
                    self.assertFalse(inst.registry.remove_plugin("demoapp", expected_id=12))
                    self.assertEqual(inst.registry.load()["demoapp"], record)

    def test_release_gate_ui_closures_tamper_and_secret_scan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            with self.subTest("ui_closures_and_release_gate"):
                with self.assertRaisesRegex(VerificationError, "Missing pinned MiBee"):
                    verify_release_catalog(self._full_catalog_dir, repo_root=None, allow_missing_rclone=True)
                by_id = {p["id"]: p for p in json.loads((self._full_catalog_dir / "catalog.json").read_text(encoding="utf-8"))["packages"]}
                self.assertCountEqual(by_id, ALL_PLUGIN_IDS)
                for pid in STANDALONE_WORKBENCH_PLUGIN_IDS:
                    with zipfile.ZipFile(self._full_catalog_dir / by_id[pid]["bundle"]) as zf:
                        names = set(zf.namelist())
                    for rel in ("ui/index.html", "ui/styles.css", "ui/theme-init.js", f"ui/assets/{pid}.js"):
                        self.assertIn(rel, names, f"{pid} missing {rel}")

            with self.subTest("checksum_rogue_files_forbidden_names_and_private_key_scan"):
                catalog, _, _ = build_sample_catalog(work)
                fake_repo = work / "fake-repo"
                fake_repo.mkdir()
                (fake_repo / "guide.txt").write_text("public", encoding="utf-8")
                with patch.object(verify_release, "_smoke_verify_vendored_runtime", wraps=verify_release._smoke_verify_vendored_runtime) as smoke:
                    verified = verify_release_catalog(catalog, repo_root=fake_repo)
                self.assertEqual(smoke.call_args.args[2], fake_repo)
                self.assertEqual(verified["verifiedPackages"], ["demoapp"])
                self.assertEqual(verified["sourceFilesScanned"], 1)

                icon_f = catalog / "icons" / "demoapp.png"
                orig_icon = icon_f.read_bytes()
                icon_f.write_bytes(orig_icon + b"x")
                with self.assertRaisesRegex(VerificationError, "Checksum mismatch"):
                    verify_release_catalog(catalog, repo_root=None)
                icon_f.write_bytes(orig_icon)

                for rogue_rel in ("bundles/verification.json", "icons/SHA256SUMS.txt"):
                    rp = catalog / rogue_rel
                    rp.write_text("stray", encoding="utf-8")
                    with self.assertRaisesRegex(VerificationError, "SHA256SUMS.txt file list mismatch"):
                        verify_release_catalog(catalog, repo_root=None)
                    rp.unlink()

                for name, content, diagnostic in (
                    ("gateway-proxy-token", b"secret", "forbidden file name"),
                    ("lan-auth.json", b"{}", "forbidden file name"),
                    ("leaked.txt", b"-----BEGIN " + b"EC PRIVATE KEY-----\nx\n", "private_key"),
                ):
                    with self.subTest(source_file=name):
                        path = fake_repo / name
                        path.write_bytes(content)
                        try:
                            with self.assertRaises(VerificationError) as blocked:
                                verify_release_catalog(catalog, repo_root=fake_repo)
                            self.assertIn(f"{name} ({diagnostic})", str(blocked.exception))
                        finally:
                            path.unlink()

    def test_webdav_rclone_binary_verification_and_packaging(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            rc_cat = work / "rc-cat"
            rc_key = work / "keys" / "rc.pem"
            ensure_signing_key(rc_key, rc_cat / "repository-public.pem", create=True)
            webdav_adapter = work / "webdav"
            shutil.copytree(REPO_ROOT / "adapters" / "webdav", webdav_adapter)
            bundle_args = dict(adapter_dir=webdav_adapter, catalog_dir=rc_cat, signing_key=rc_key)
            rclone_bin = work / "rclone"
            with self.assertRaisesRegex(RuntimeError, "rclone"):
                build_plugin_bundle(**bundle_args, rclone_bin=rclone_bin)
            rclone_bin.write_bytes(b"\x7fELF" + b"\x00" * 32)
            with self.assertRaisesRegex(RuntimeError, "rclone binary SHA-256 mismatch"):
                build_plugin_bundle(**bundle_args, rclone_bin=rclone_bin, allow_missing_rclone=True)

            # Exercise a matching pin and executable packaging with a test-only adapter.
            spec_path = webdav_adapter / "spec.json"
            spec = json.loads(spec_path.read_text(encoding="utf-8"))
            spec["rcloneBinary"]["sha256"] = sha256_digest(rclone_bin)
            spec_path.write_text(json.dumps(spec), encoding="utf-8")
            pkg_rc = build_plugin_bundle(**bundle_args, rclone_bin=rclone_bin, allow_missing_rclone=True)
            with zipfile.ZipFile(rc_cat / pkg_rc["bundle"]) as zf:
                self.assertEqual((zf.getinfo("runtime/bin/rclone").external_attr >> 16) & 0o777, 0o755)

    def test_nvr_build_rejects_wrong_engine_even_with_offline_option(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            binary = work / "mibee-nvr"
            binary.write_bytes(b"incorrect release")
            with self.assertRaisesRegex(RuntimeError, "mibee-nvr binary SHA-256 mismatch"):
                build_plugin_bundle(
                    REPO_ROOT / "adapters/nvr", work / "catalog", self._signing_key,
                    mibee_nvr_bin=binary, allow_missing_mibee_nvr=True,
                )

    def test_catalog_cli_reuses_local_development_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            key = home / ".config" / "xiaomi-nas-plugin-hub" / "signing-key.pem"
            output = home / "catalog"
            argv = ["--output", str(output), "--plugins", "devicemanager"]
            with patch.object(Path, "home", return_value=home), patch.dict(os.environ, XMHUB_SIGNING_KEY=""):
                with contextlib.redirect_stdout(io.StringIO()) as first:
                    self.assertEqual(build_catalog_cli(argv), 0)
                fingerprint = public_key_der_sha256(output / "repository-public.pem")
                self.assertTrue(key.is_file())
                if os.name == "posix":
                    self.assertEqual(key.stat().st_mode & 0o777, 0o600)
                with contextlib.redirect_stdout(io.StringIO()) as second:
                    self.assertEqual(build_catalog_cli(argv), 0)
                self.assertEqual(public_key_der_sha256(output / "repository-public.pem"), fingerprint)
                for summary, action in ((first, "created"), (second, "reused")):
                    self.assertIn(f"signing-key={key.resolve()} ({action})", summary.getvalue())
                    self.assertIn(f"public-key sha256={fingerprint}", summary.getvalue())

    def test_concurrent_first_builds_share_one_signing_identity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            key = work / "keys" / "signing.pem"
            first_generation = threading.Barrier(2, timeout=15)
            real_run = subprocess.run

            def run(cmd, *args, **kwargs):
                if cmd[1] == "ecparam":
                    first_generation.wait()
                return real_run(cmd, *args, **kwargs)

            def build(output: str) -> dict[str, Any]:
                return build_catalog(work / output, key, create_key=True, plugin_ids=["devicemanager"])

            with patch("hub.signing.subprocess.run", side_effect=run), ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(build, ("catalog-a", "catalog-b")))

            persisted_fp = ensure_signing_key(key, work / "public.pem")
            self.assertCountEqual([result["keyCreated"] for result in results], [True, False])
            for result in results:
                self.assertEqual(public_key_der_sha256(Path(result["publicKey"])), persisted_fp)
                self.assertEqual(result["fingerprint"], persisted_fp)

    def test_build_catalog_atomic_swap_and_interrupted_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            out_dir = work / "cat-ops"
            out_dir.mkdir()
            (out_dir / "README.txt").write_text("keep me", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "Signing private key must reside outside"):
                build_catalog(output_dir=out_dir, signing_key=out_dir / "k.pem", create_key=True, plugin_ids=["devicemanager"])
            with self.assertRaisesRegex(RuntimeError, "outside the repository"):
                build_catalog(output_dir=out_dir, signing_key=REPO_ROOT / "signing-key.pem")
            ext_key = work / "keys" / "ops.pem"
            with self.assertRaisesRegex(RuntimeError, "non-catalog entries"):
                build_catalog(output_dir=out_dir, signing_key=ext_key, create_key=True, plugin_ids=["devicemanager"])
            self.assertEqual((out_dir / "README.txt").read_text(encoding="utf-8"), "keep me")
            shutil.rmtree(out_dir)

            build_catalog(output_dir=out_dir, signing_key=ext_key, create_key=True, plugin_ids=["devicemanager", "dockerctl"])
            self.assertTrue(any((out_dir / "bundles").glob("dockerctl-*.bundle.zip")))
            build_catalog(output_dir=out_dir, signing_key=ext_key, plugin_ids=["devicemanager"])
            self.assertFalse(any((out_dir / "bundles").glob("dockerctl-*.bundle.zip")))

            backup_dir = out_dir.parent / f".{out_dir.name}.catalog-backup"
            real_rename, calls = os.rename, 0
            def _ctrl_c(src: object, dst: object) -> None:
                nonlocal calls
                calls += 1
                if calls == 2:
                    raise KeyboardInterrupt("Ctrl+C")
                real_rename(src, dst)
            with patch("scripts.build_catalog.os.rename", side_effect=_ctrl_c):
                with self.assertRaises(KeyboardInterrupt):
                    build_catalog(output_dir=out_dir, signing_key=ext_key, plugin_ids=["devicemanager", "dockerctl"])
            self.assertFalse(backup_dir.exists())
            verify_release_catalog(out_dir, repo_root=None)

            # SIGKILL orphan recovery precedes checking the next requested plugin.
            real_rename(out_dir, backup_dir)
            out_dir.mkdir()
            with self.assertRaisesRegex(RuntimeError, "Unknown plugin"):
                build_catalog(output_dir=out_dir, signing_key=ext_key, plugin_ids=["unknown"])
            self.assertFalse(backup_dir.exists())
            real_rename(out_dir, backup_dir)
            out_dir.mkdir()
            (out_dir / "catalog.json").write_text('{"corrupt":true}', encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "Ambiguous catalog recovery state"):
                build_catalog(output_dir=out_dir, signing_key=ext_key, plugin_ids=["devicemanager"])
            self.assertTrue(backup_dir.is_dir())
            verify_release_catalog(backup_dir, repo_root=None)

    def test_semver_comparison_and_restore_template_sync(self) -> None:
        self.assertEqual(compare_semver("1.0.0", "2.0.0"), -1)
        self.assertEqual(compare_semver("0.2.0-rc5", "0.2.0"), -1)
        self.assertEqual(compare_semver("1.0.0-rc10", "1.0.0-rc2"), -1)
        self.assertEqual(compare_semver("1.0.0-rc1", "1.0.0-rc.1"), 1)
        self.assertEqual(DEFAULT_HUB_RESTORE_TEMPLATE.strip(), HUB_RESTORE_TEMPLATE_PATH.read_text(encoding="utf-8").strip())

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

    def test_adapter_install_rollback_aborts_on_stop_failure(self) -> None:
        for pid, service_name in (
            ("dockerctl", "xiaomi-dockerctl.service"),
            ("pcbackup", "xiaomi-pcbackup.service"),
            ("motrix", "motrix-web-proxy.service"),
        ):
            with self.subTest(plugin=pid), tempfile.TemporaryDirectory() as tmp:
                nas_root = Path(tmp) / "nas"
                inst = HubInstaller(self._full_catalog_dir, self._full_pub_key, user_id="u10001", root=nas_root, execute_system=False)
                unit_path = nas_root / "etc/systemd/system" / service_name

                def _fail_nginx(cmd: list[str]) -> None:
                    if cmd == ["nginx", "-t"]:
                        raise HubError("nginx fail")

                with patch.object(inst, "_run_cmd", side_effect=_fail_nginx):
                    with self.assertRaises(HubError):
                        inst.install(pid)
                self.assertFalse(unit_path.exists())

                events: list[str] = []
                orig_rm = installer_mod._remove_path
                state_target = inst.state_dir / f"{pid}.json"
                orig_atomic = installer_mod.atomic_write_json

                def _spy_cmd(cmd: list[str], svc: str = service_name) -> None:
                    if cmd == ["systemctl", "restart", svc]:
                        events.append("start")
                    elif cmd == ["systemctl", "stop", svc]:
                        self.assertTrue(unit_path.exists())
                        events.append("stop")

                def _fail_state(p: Path, payload: Any, mode: int = 0o644) -> None:
                    if p == state_target:
                        events.append("state_fail")
                        raise OSError("ENOSPC")
                    orig_atomic(p, payload, mode=mode)

                with (
                    patch.object(inst, "_run_cmd", side_effect=_spy_cmd),
                    patch.object(inst, "_unit_query", return_value=False),
                    patch("hub.installer._remove_path", side_effect=lambda t: (events.append("rm_unit") if t == unit_path else None, orig_rm(t))[1]),
                    patch("hub.installer.atomic_write_json", side_effect=_fail_state),
                ):
                    with self.assertRaises(HubError):
                        inst.install(pid)
                self.assertEqual(events[:4], ["start", "state_fail", "stop", "rm_unit"])
                self.assertFalse(unit_path.exists())

                def _fail_stop(cmd: list[str], svc: str = service_name) -> None:
                    if cmd == ["systemctl", "stop", svc]:
                        raise HubError("stop timed out")

                with (
                    patch.object(inst, "_run_cmd", side_effect=_fail_stop),
                    patch("hub.installer.atomic_write_json", side_effect=_fail_state),
                ):
                    with self.assertRaisesRegex(HubError, "rollback was aborted"):
                        inst.install(pid)
                self.assertTrue(unit_path.is_file())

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

    @unittest.skipUnless(os.name == "posix", "POSIX snapshot ownership")
    def test_snapshot_copy_preserves_foreign_ownership_only_for_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src, dst = Path(tmp) / "state", Path(tmp) / "copy"
            src.mkdir(mode=0o700)
            (src / "config").write_bytes(b"private")
            (src / "config").chmod(0o2600)
            (src / "link").symlink_to("../missing")
            uid, gid = os.geteuid() + 1, os.getegid() + 1
            lstat = Path.lstat
            def foreign_source(path):
                st = lstat(path)
                if path == src or src in path.parents:
                    return os.stat_result((*st[:4], uid, gid, *st[6:]))
                return st
            with (patch.object(Path, "lstat", foreign_source),
                  patch.object(os, "chown") as chown,
                  patch.object(os, "geteuid", return_value=0) as euid):
                installer_mod._replace_tree_or_file(src, dst, snapshot=True)
                self.assertCountEqual(
                    [(call.args[0].name, *call.args[1:], call.kwargs) for call in chown.call_args_list],
                    [(name, uid, gid, {"follow_symlinks": False}) for name in ("new", "config", "link")],
                )
                self.assertEqual((dst / "config").stat().st_mode & 0o7777, 0o2600)
                self.assertEqual(os.readlink(dst / "link"), "../missing")
                chown.reset_mock()
                installer_mod._replace_tree_or_file(src, dst)
                euid.return_value = 1000
                installer_mod._replace_tree_or_file(src, dst, snapshot=True)
                chown.assert_not_called()

    def test_snapshot_replace_retains_existing_target_on_copy_or_rename_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src, dst = root / "source", root / "live"
            for path in (src, dst):
                path.mkdir()
            (src / "data").write_bytes(b"new")
            (dst / "data").write_bytes(b"old")
            def partial_copy(_src, new, **kwargs):
                new.mkdir()
                (new / "truncated").write_bytes(b"x")
                raise OSError(errno.ENOSPC, "full")
            replace = os.replace
            def fail_rename(source, target):
                if target == dst and Path(source).name == "new":
                    raise OSError(errno.EIO, "rename failed")
                return replace(source, target)
            for failure in (patch.object(installer_mod, "_copy_tree_or_file", side_effect=partial_copy),
                            patch.object(os, "replace", side_effect=fail_rename)):
                with failure, self.assertRaises(OSError):
                    installer_mod._replace_tree_or_file(src, dst, snapshot=True)
                self.assertEqual((dst / "data").read_bytes(), b"old")
                self.assertFalse((dst / "truncated").exists())
                self.assertEqual(list(root.glob(".hub-copy-*")), [])
            if os.name == "posix":
                src_link = root / "src-link"
                src_link.symlink_to(src, target_is_directory=True)
                with patch.object(Path, "symlink_to", side_effect=OSError("links unsupported")), self.assertRaises(OSError):
                    installer_mod._replace_tree_or_file(src_link, dst)
                self.assertEqual((dst / "data").read_bytes(), b"old")
            if hasattr(os, "mkfifo"):
                os.mkfifo(src / "pipe")
                with patch.object(os, "geteuid", return_value=0), self.assertRaisesRegex(HubError, "special file"):
                    installer_mod._replace_tree_or_file(src, dst, snapshot=True)
                self.assertEqual((dst / "data").read_bytes(), b"old")

    @unittest.skipUnless(os.name == "posix" and os.geteuid() == 0, "requires POSIX root")
    def test_root_clean_rollback_restores_foreign_owner(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "nas"
            inst = HubInstaller(self._full_catalog_dir, self._full_pub_key, "u10001", root=root, execute_system=False)
            inst.install("dockerctl")
            self._seed_docker_clean_fixtures(root)
            state = root / "data/backup/plugins/dockerctl/state"
            config = state / "ui.json"
            state.chmod(0o700)
            config.chmod(0o600)
            try:
                for p in (state, config):
                    os.chown(p, 65534, 65534)
            except OSError as exc:
                if exc.errno not in (errno.EINVAL, errno.EPERM):
                    raise
                self.skipTest("fixture needs a mapped non-root owner and CAP_CHOWN")
            def fail_after_cleanup(cmd):
                if cmd == ["nginx", "-t"]:
                    self.assertFalse(state.exists())
                    raise HubError("fixture rollback")
            with patch.object(inst, "_run_cmd", side_effect=fail_after_cleanup):
                with self.assertRaisesRegex(HubError, "fixture rollback"):
                    inst.install("dockerctl", clean_mode="config")
            for p, mode in ((state, 0o700), (config, 0o600)):
                st = p.stat()
                self.assertEqual((st.st_uid, st.st_gid, st.st_mode & 0o777), (65534, 65534, mode))
            self.assertEqual(config.read_text(encoding="utf-8"), '{"theme":"dark"}')

    def test_rollback_copy_failure_preserves_original_backup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            nas_root = Path(tmp) / "nas"
            inst = HubInstaller(self._full_catalog_dir, self._full_pub_key, user_id="u10001", root=nas_root, execute_system=False)
            inst.install("dockerctl")
            old_unit = nas_root / "etc/systemd/system/xiaomi-dockerctl.service"
            old_bytes = old_unit.read_bytes()
            orig_replace = installer_mod._replace_tree_or_file
            def fail_restore(src, dst, **kwargs):
                if dst == old_unit and "backups" in src.parts:
                    raise OSError("ENOSPC while restoring")
                return orig_replace(src, dst, **kwargs)
            with patch.object(inst, "_run_cmd", side_effect=lambda cmd: (_ for _ in ()).throw(HubError("nginx fail")) if cmd == ["nginx", "-t"] else None), patch("hub.installer._replace_tree_or_file", side_effect=fail_restore):
                with self.assertRaises((HubError, OSError)):
                    inst.install("dockerctl")
            retained = list((inst.hub_root / "backups").glob("*/service"))
            self.assertTrue(retained)
            self.assertEqual(retained[-1].read_bytes(), old_bytes)

    def test_partial_rollback_restores_registry_and_restarts_only_usable_runtime(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            v1, key, _ = build_sample_catalog(work / "v1")
            v2, _, _ = build_sample_catalog(work / "v2", version="0.2.0", signing_key=work / "v1/keys/test-signing.pem")
            for fail_key in ("icon", "current"):
                with self.subTest(fail_key=fail_key):
                    nas = work / fail_key
                    old = HubInstaller(v1, key, "u10001", root=nas, execute_system=False)
                    old.install("demoapp")
                    original = old.registry.load()["demoapp"]
                    inst = HubInstaller(v2, key, "u10001", root=nas, execute_system=True)
                    replace = installer_mod._replace_tree_or_file
                    def fail_restore(src, dst, **kwargs):
                        if src.name == fail_key and src.parent.parent == inst.hub_root / "backups":
                            raise OSError("fixture restore error")
                        return replace(src, dst, **kwargs)
                    with (patch.object(inst, "_run_cmd") as cmd,
                          patch.object(inst, "_unit_query", return_value=False),
                          patch.object(inst, "_wait_health"),
                          patch.object(inst, "_write_retained_record", side_effect=OSError("fixture install error")),
                          patch.object(installer_mod, "_replace_tree_or_file", side_effect=fail_restore)):
                        with self.assertRaises(HubError) as failed:
                            inst.install("demoapp")
                    self.assertEqual(failed.exception.code, "ROLLBACK_INCOMPLETE")
                    self.assertIn("fixture install error", str(failed.exception))
                    self.assertIn("fixture restore error", str(failed.exception))
                    self.assertEqual(inst.registry.load()["demoapp"], original)
                    self.assertEqual(json.loads((inst.state_dir / "demoapp.json").read_bytes())["manifest"]["version"], "0.1.0")
                    current = nas / "data/plugin/demoapp/current"
                    self.assertTrue((current / "server.py").is_file())
                    self.assertIn("0.2.0" if fail_key == "current" else "0.1.0", (current / "server.py").read_text())
                    self.assertEqual(sum(c.args[0] == ["systemctl", "restart", "xiaomi-demoapp.service"]
                                         for c in cmd.call_args_list), 1 if fail_key == "current" else 2)
                    saved = list((inst.hub_root / "backups").glob("*/state"))
                    self.assertEqual(len(saved), 1)
                    self.assertIn(str(saved[0].parent), str(failed.exception))

    def test_cleanup_error_does_not_undo_committed_install(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            v1, key, _ = build_sample_catalog(work / "v1")
            v2, _, _ = build_sample_catalog(work / "v2", version="0.2.0", signing_key=work / "v1/keys/test-signing.pem")
            nas = work / "nas"
            HubInstaller(v1, key, "u10001", root=nas, execute_system=False).install("demoapp")
            inst = HubInstaller(v2, key, "u10001", root=nas, execute_system=False)
            iterdir = Path.iterdir
            def fail_prune(path):
                if path == inst.hub_root / "releases":
                    raise OSError("cannot list superseded Hub releases")
                return iterdir(path)
            with patch.object(Path, "iterdir", fail_prune):
                self.assertTrue(inst.install("demoapp")["ok"])
            self.assertIn("0.2.0", (nas / "data/plugin/demoapp/current/server.py").read_text())
            self.assertEqual(inst.registry.load()["demoapp"]["info"]["version"], "0.2.0")
            self.assertEqual(json.loads((inst.state_dir / "demoapp.json").read_bytes())["manifest"]["version"], "0.2.0")

    def test_manifest_validation_atomic_link_swap_and_fresh_rollback_disables_restore(self) -> None:
        with self.assertRaises(SignatureError):
            validate_manifest({
                "schemaVersion": 1, "id": "demo", "name": "Demo", "version": "1.0.0", "pluginId": 1001, "port": 18888,
                "paths": {"releaseRoot": "/data/plugin/demo", "uiKey": "demo", "iconName": "demo.icon"},
                "service": "xiaomi-demo.service", "nginx": "xiaomi-demo.conf", "healthPath": "/healthz",
                "requirements": "runtime/../outside.txt", "registry": {},
            })

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            with self.subTest("atomic_link_or_copy_dir_cleans_temp_slots"):
                slot = work / "slot/current"
                ta, tb = work / "a", work / "b"
                ta.mkdir(); tb.mkdir()
                _link_or_copy_dir(ta, slot)
                _link_or_copy_dir(tb, slot)
                self.assertEqual([p.name for p in slot.parent.iterdir()], ["current"])

            with self.subTest("fresh_install_rollback_disables_newly_enabled_restore_unit"):
                fresh_root = work / "fresh-root"
                (fresh_root / "etc/systemd/system").mkdir(parents=True)
                (fresh_root / "etc/systemd/system/xiaomi-plugin-hub-restore.service").write_text("[Unit]\n", encoding="utf-8")
                inst_rb = HubInstaller(self._full_catalog_dir, self._full_pub_key, "u10001", root=fresh_root, execute_system=True)
                cmds: list[list[str]] = []
                def _fail_restart(cmd: list[str]) -> None:
                    cmds.append(list(cmd))
                    if cmd[:2] == ["systemctl", "restart"]:
                        raise HubError("restart fail")
                with (
                    patch.object(inst_rb, "_unit_query", return_value=False),
                    patch.object(inst_rb, "_run_cmd", side_effect=_fail_restart),
                    patch.object(inst_rb, "_run_cmd_best_effort", side_effect=lambda c: cmds.append(list(c))),
                ):
                    with self.assertRaises(HubError):
                        inst_rb.install("devicemanager")
                self.assertIn(["systemctl", "disable", "xiaomi-plugin-hub-restore.service"], cmds)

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

    @staticmethod
    def _seed_docker_clean_fixtures(root_dir: Path) -> None:
        for rel, txt in (
            ("data/backup/plugins/dockerctl/state/ui.json", '{"theme":"dark"}'),
            ("data/backup/plugins/dockerctl/compose/app/c.yaml", "services: {}\n"),
            ("data/plugin/dockerctl/bin/docker-compose", "#!/bin/sh\n"),
        ):
            p = root_dir / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(txt, encoding="utf-8")

    def test_clean_mode_tiers_sentinel_protection_and_symlink_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            nas_root = Path(tmp) / "nas-root"
            inst = HubInstaller(self._full_catalog_dir, self._full_pub_key, "u10001", root=nas_root, execute_system=False)

            pool_file = nas_root / "nas/pool0/downloads/movie.mkv"
            docker_vol = nas_root / "data/docker/volumes/myvol/data.txt"
            official_state = nas_root / "data/plugin/baidupan/state/keep.txt"
            for sentinel, txt in ((pool_file, "movie"), (docker_vol, "vol"), (official_state, "official")):
                sentinel.parent.mkdir(parents=True, exist_ok=True)
                sentinel.write_text(txt, encoding="utf-8")

            with self.subTest("uninstall_clean_tiers_dockerctl"):
                inst.install("dockerctl")
                self._seed_docker_clean_fixtures(nas_root)
                self.assertEqual(inst.uninstall("dockerctl")["cleanedPaths"], [])
                self.assertTrue((nas_root / "data/backup/plugins/dockerctl/state/ui.json").is_file())

                inst.install("dockerctl")
                self.assertEqual(inst.uninstall("dockerctl", clean_mode="config")["cleanedPaths"], ["/data/backup/plugins/dockerctl/state"])
                self.assertFalse((nas_root / "data/backup/plugins/dockerctl/state").exists())
                self.assertTrue((nas_root / "data/backup/plugins/dockerctl/compose/app/c.yaml").is_file())
                self.assertTrue((nas_root / "data/plugin/dockerctl/bin/docker-compose").is_file())

                inst.install("dockerctl")
                self._seed_docker_clean_fixtures(nas_root)
                self.assertEqual(
                    inst.uninstall("dockerctl", clean_mode="all")["cleanedPaths"],
                    ["/data/backup/plugins/dockerctl/state", "/data/backup/plugins/dockerctl/compose", "/data/plugin/dockerctl/bin"],
                )
                self.assertFalse((nas_root / "data/plugin/dockerctl/bin").exists())

            recording = nas_root / "nas/pool0/u10001/data/cameras/lobby.mp4"
            recording.parent.mkdir(parents=True)
            recording.write_bytes(b"recorded media")
            for mode in ("none", "config", "all"):
                with self.subTest(nvr_uninstall=mode):
                    inst.install("nvr")
                    unit = (nas_root / "etc/systemd/system/xiaomi-nvr.service").read_text(encoding="utf-8")
                    self.assertIn("--install-state /data/plugin/plugin-hub/state/nvr.json", unit)
                    config = nas_root / "data/backup/plugins/nvr/state/plugin-config.json"
                    config.parent.mkdir(parents=True, exist_ok=True)
                    config.write_text('{"recordingDir":"cameras"}', encoding="utf-8")
                    result = inst.uninstall("nvr", clean_mode=mode)
                    self.assertEqual(result["cleanedPaths"], [] if mode == "none" else ["/data/backup/plugins/nvr/state"])
                    self.assertEqual(config.exists(), mode == "none")
                    self.assertEqual(recording.read_bytes(), b"recorded media")

            with self.subTest("motrix_qbittorrent_and_devicemanager_clean_targets"):
                inst.install("motrix")
                for rel in ("data/backup/plugins/motrix/state/t.json", "data/plugin/motrix/engine-config/aria2.conf"):
                    p = nas_root / rel
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text("x", encoding="utf-8")
                self.assertEqual(inst.uninstall("motrix", clean_mode="all")["cleanedPaths"], ["/data/backup/plugins/motrix/state", "/data/plugin/motrix/engine-config"])
                self.assertEqual(inst._resolve_clean_targets("qbittorrent", "config"), ["/data/backup/plugins/qbittorrent/state", "/data/plugin/qbittorrent/engine-config"])

                inst.install("devicemanager")
                dm_cfg = nas_root / "data/plugin/xiaomi-device-manager/state/config.json"
                dm_cfg.parent.mkdir(parents=True, exist_ok=True)
                dm_cfg.write_text("{}", encoding="utf-8")
                self.assertEqual(inst.uninstall("devicemanager", clean_mode="config")["cleanedPaths"], ["/data/plugin/xiaomi-device-manager/state"])

            self.assertEqual(pool_file.read_text(encoding="utf-8"), "movie")
            self.assertEqual(docker_vol.read_text(encoding="utf-8"), "vol")
            self.assertEqual(official_state.read_text(encoding="utf-8"), "official")

            inst.install("dockerctl")
            self._seed_docker_clean_fixtures(nas_root)
            with self.subTest("clean_install_rollback_restores_backed_up_config"):
                private = nas_root / "data/backup/plugins/dockerctl/state"
                private.chmod(0o700)
                config = private / "ui.json"
                config.chmod(0o600)
                inst_sys = HubInstaller(self._full_catalog_dir, self._full_pub_key, "u10001", root=nas_root, execute_system=True)
                cmds: list[list[str]] = []
                def _fail_re(cmd: list[str]) -> None:
                    cmds.append(list(cmd))
                    if cmd[:2] == ["systemctl", "restart"]:
                        raise HubError("restart fail")
                with (
                    patch.object(inst_sys, "_unit_query", return_value=False),
                    patch.object(inst_sys, "_run_cmd", side_effect=_fail_re),
                    patch.object(inst_sys, "_run_cmd_best_effort", side_effect=lambda c: cmds.append(list(c))),
                ):
                    with self.assertRaisesRegex(HubError, "restart fail"):
                        inst_sys.install("dockerctl", clean_mode="config")
                self.assertLess(cmds.index(["systemctl", "stop", "xiaomi-dockerctl.service"]), cmds.index(["systemctl", "restart", "xiaomi-dockerctl.service"]))
                self.assertEqual((private / "ui.json").read_text(encoding="utf-8"), '{"theme":"dark"}')
                if os.name == "posix":
                    self.assertEqual(private.stat().st_mode & 0o777, 0o700)
                    self.assertEqual(config.stat().st_mode & 0o777, 0o600)

            with self.subTest("invalid_clean_mode_paths_and_symlink_guards"):
                with self.assertRaisesRegex(HubError, "Invalid cleanMode"):
                    inst.uninstall("dockerctl", clean_mode="bogus")
                for bad in ("rel/p", "/data/plugin/dockerctl/../etc", "/nas/pool0/downloads", "/data/docker/volumes", "/etc/passwd"):
                    with self.assertRaises(HubError):
                        inst._verify_safe_clean_target(bad)
                orig_is_link = Path.is_symlink
                target_st = nas_root / "data/backup/plugins/dockerctl/state"
                with patch.object(Path, "is_symlink", autospec=True, side_effect=lambda s: True if s == target_st else orig_is_link(s)):
                    with self.assertRaisesRegex(HubError, "Refusing symlink in clean target path"):
                        inst.uninstall("dockerctl", clean_mode="config")
                self.assertTrue((target_st / "ui.json").is_file())

    def test_clean_mode_cli_flags_and_execution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            nas_root = Path(tmp) / "nas-root"
            inst = HubInstaller(self._full_catalog_dir, self._full_pub_key, "u10001", root=nas_root, execute_system=False)
            inst.install("dockerctl")
            self._seed_docker_clean_fixtures(nas_root)

            base_argv = ["--catalog-dir", str(self._full_catalog_dir), "--public-key", str(self._full_pub_key), "--user-id", "u10001", "--root", str(nas_root), "--no-system"]
            with self.assertRaises(SystemExit) as cm:
                hub_cli.main([*base_argv, "install", "dockerctl", "--clean-config", "--clean-all"])
            self.assertEqual(cm.exception.code, 2)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.assertEqual(hub_cli.main([*base_argv, "uninstall", "dockerctl", "--clean-all"]), 0)
            self.assertEqual(json.loads(buf.getvalue())["cleanMode"], "all")

    def test_clean_mode_http_api_confirm_gate_and_engine_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            http_root = Path(tmp) / "http-nas"
            installer = HubInstaller(
                self._full_catalog_dir, self._full_pub_key, "u10001", root=http_root, execute_system=False,
                engine_container_checker=lambda pid: (pid == "qbittorrent", "The managed qBittorrent container exists"),
            )
            password = "installer-test-password"
            srv = HubWebServer(("127.0.0.1", 0), installer=installer, trusted_proxy=False)
            srv.lan_auth.reset_password(password)
            start_test_server(srv)
            try:
                base_url = f"http://127.0.0.1:{srv.server_address[1]}"
                opener = http.cookiejar.CookieJar()
                open_fn = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(opener)).open
                _, auth, _ = json_request(open_fn, f"{base_url}/api/auth/login", {"userId": "u10001", "password": password})
                hdrs = {"X-Hub-Session": auth["sessionToken"], "X-CSRF-Token": auth["csrfToken"]}

                st, b, _ = json_request(open_fn, f"{base_url}/api/install", {"id": "dockerctl", "cleanMode": "config"}, headers=hdrs)
                self.assertEqual((st, b.get("errorCode")), (409, "CLEAN_CONFIRM_REQUIRED"))
                st, b, _ = json_request(open_fn, f"{base_url}/api/uninstall", {"id": "dockerctl", "cleanMode": "config", "confirmClean": "yes"}, headers=hdrs)
                self.assertEqual((st, b.get("errorCode")), (400, "INVALID_REQUEST"))

                self._seed_docker_clean_fixtures(http_root)
                st, b, _ = json_request(open_fn, f"{base_url}/api/install", {"id": "dockerctl", "cleanMode": "config", "confirmClean": True}, headers=hdrs)
                self.assertEqual((st, b["ok"], b["cleanMode"]), (200, True, "config"))
                self.assertFalse((http_root / "data/backup/plugins/dockerctl/state").exists())
                self.assertTrue((http_root / "data/backup/plugins/dockerctl/compose/app/c.yaml").is_file())

                self._seed_docker_clean_fixtures(http_root)
                st, b, _ = json_request(open_fn, f"{base_url}/api/uninstall", {"id": "dockerctl", "cleanMode": "all", "confirmClean": True}, headers=hdrs)
                self.assertEqual((st, b["ok"], b["cleanMode"]), (200, True, "all"))
                self.assertFalse((http_root / "data/plugin/dockerctl/bin").exists())

                installer.install("qbittorrent")
                for action in ("install", "uninstall"):
                    with self.subTest(action=action):
                        st, b, _ = json_request(open_fn, f"{base_url}/api/{action}", {"id": "qbittorrent", "cleanMode": "config", "confirmClean": True}, headers=hdrs)
                        self.assertEqual((st, b.get("errorCode")), (409, "ENGINE_CONTAINER_EXISTS"))
            finally:
                srv.shutdown()
                srv.server_close()

    def test_download_clean_config_guards_against_existing_engine_container(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            nas_root = work / "nas-root"
            container_present = [True]
            inst = HubInstaller(
                self._full_catalog_dir,
                self._full_pub_key,
                "u10001",
                root=nas_root,
                execute_system=False,
                engine_container_checker=lambda pid: (
                    container_present[0],
                    f"检测到受管下载引擎容器 xiaomi-hub-{pid} 仍存在，请先卸载容器" if container_present[0] else "",
                ),
            )
            inst.install("qbittorrent")
            qb_state = nas_root / "data/backup/plugins/qbittorrent/state/qbittorrent-webui-credentials.json"
            qb_conf = nas_root / "data/plugin/qbittorrent/engine-config/qBittorrent/qBittorrent.conf"
            for p, content in ((qb_state, '{"password":"pw"}'), (qb_conf, "[Preferences]\n")):
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(content, encoding="utf-8")

            with self.subTest("install_and_uninstall_refuse_config_clean_while_container_exists"):
                for op in ("install", "uninstall"):
                    with self.assertRaises(HubError) as ctx:
                        getattr(inst, op)("qbittorrent", clean_mode="config")
                    self.assertEqual(ctx.exception.code, "ENGINE_CONTAINER_EXISTS")
                self.assertEqual(qb_state.read_text(encoding="utf-8"), '{"password":"pw"}')
                self.assertEqual(qb_conf.read_text(encoding="utf-8"), "[Preferences]\n")
                self.assertTrue((nas_root / "etc/systemd/system/xiaomi-qbittorrent.service").is_file())

            with self.subTest("default_none_mode_still_succeeds_and_clean_succeeds_after_container_removed"):
                self.assertEqual(inst.install("qbittorrent", clean_mode="none")["ok"], True)
                container_present[0] = False
                res_un = inst.uninstall("qbittorrent", clean_mode="config")
                self.assertEqual(res_un["cleanedPaths"], ["/data/backup/plugins/qbittorrent/state", "/data/plugin/qbittorrent/engine-config"])
                self.assertFalse(qb_conf.exists())

            with self.subTest("execute_system_docker_inspect_ps_volume_and_daemon_down_guards"):
                sys_root = work / "sys-nas"
                inst_sys = HubInstaller(self._full_catalog_dir, self._full_pub_key, "u10001", root=sys_root, execute_system=True, docker_bin="/data/docker/docker")
                mx_cfg = sys_root / "data/plugin/motrix/engine-config/aria2.conf"
                mx_cfg.parent.mkdir(parents=True, exist_ok=True)
                mx_cfg.write_text("rpc-secret=x\n", encoding="utf-8")

                # 1) docker inspect rc=0 -> ENGINE_CONTAINER_EXISTS
                with patch("hub.installer.subprocess.run", return_value=subprocess.CompletedProcess(["docker"], 0, "[{}]", "")):
                    with self.assertRaises(HubError) as ctx_insp:
                        inst_sys._ensure_clean_targets_not_in_use("motrix", "config")
                    self.assertEqual(ctx_insp.exception.code, "ENGINE_CONTAINER_EXISTS")

                # 2) docker inspect No such, docker ps --filter volume returns container -> ENGINE_CONTAINER_EXISTS
                def _ps_hit(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
                    if cmd[1] == "inspect":
                        return subprocess.CompletedProcess(cmd, 1, "", "Error: No such object: xiaomi-hub-motrix")
                    self.assertIn("volume=/data/plugin/motrix/engine-config", cmd)
                    return subprocess.CompletedProcess(cmd, 0, "xiaomi-hub-motrix\n", "")

                with patch("hub.installer.subprocess.run", side_effect=_ps_hit):
                    with self.assertRaises(HubError) as ctx_ps:
                        inst_sys._ensure_clean_targets_not_in_use("motrix", "config")
                    self.assertEqual(ctx_ps.exception.code, "ENGINE_CONTAINER_EXISTS")

                def _descendant_mount(cmd: list[str], **_kw: object):
                    if cmd[1] == "inspect" and cmd[-1] == "xiaomi-hub-motrix":
                        return subprocess.CompletedProcess(cmd, 1, "", "Error: No such object")
                    if cmd[1] == "ps" and "--filter" in cmd:
                        return subprocess.CompletedProcess(cmd, 0, "", "")
                    if cmd[1] == "ps":
                        return subprocess.CompletedProcess(cmd, 0, "abc123\n", "")
                    return subprocess.CompletedProcess(cmd, 0, json.dumps([{"Mounts":[{"Source":"/data/plugin/motrix/engine-config/subdir"}]}]), "")
                with patch("hub.installer.subprocess.run", side_effect=_descendant_mount):
                    with self.assertRaises(HubError) as ctx_desc:
                        inst_sys._ensure_clean_targets_not_in_use("motrix", "config")
                    self.assertEqual(ctx_desc.exception.code, "ENGINE_CONTAINER_EXISTS")

                # 3) Docker daemon unavailable with existing engine-config -> fail-closed ENGINE_CONTAINER_CHECK_FAILED
                with patch("hub.installer.subprocess.run", return_value=subprocess.CompletedProcess(["docker"], 1, "", "Cannot connect to the Docker daemon")):
                    with self.assertRaises(HubError) as ctx_df:
                        inst_sys._ensure_clean_targets_not_in_use("motrix", "config")
                    self.assertEqual((ctx_df.exception.code, ctx_df.exception.status_code), ("ENGINE_CONTAINER_CHECK_FAILED", 409))

                # 4) Missing docker binary or FileNotFoundError fail-closed with artifacts, allowed without artifacts
                with patch.object(inst_sys, "_resolve_docker_bin", return_value=None):
                    with self.assertRaises(HubError) as ctx_no_bin:
                        inst_sys._ensure_clean_targets_not_in_use("motrix", "config")
                    self.assertEqual((ctx_no_bin.exception.code, ctx_no_bin.exception.status_code), ("ENGINE_CONTAINER_CHECK_FAILED", 409))
                with patch("hub.installer.subprocess.run", side_effect=FileNotFoundError("docker")):
                    with self.assertRaises(HubError) as ctx_fnf:
                        inst_sys._ensure_clean_targets_not_in_use("motrix", "config")
                    self.assertEqual((ctx_fnf.exception.code, ctx_fnf.exception.status_code), ("ENGINE_CONTAINER_CHECK_FAILED", 409))

                # 5) Second-stage docker ps timeout or non-zero exit code fail-closed with artifacts
                def _ps_timeout(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
                    if cmd[1] == "inspect":
                        return subprocess.CompletedProcess(cmd, 1, "", "Error: No such object: xiaomi-hub-motrix")
                    raise subprocess.TimeoutExpired(cmd=cmd, timeout=10)

                def _ps_nonzero(cmd: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
                    if cmd[1] == "inspect":
                        return subprocess.CompletedProcess(cmd, 1, "", "Error: No such object: xiaomi-hub-motrix")
                    return subprocess.CompletedProcess(cmd, 1, "", "permission denied")

                for side_fx in (_ps_timeout, _ps_nonzero):
                    with patch("hub.installer.subprocess.run", side_effect=side_fx):
                        with self.assertRaises(HubError) as ctx_ps2:
                            inst_sys._ensure_clean_targets_not_in_use("motrix", "config")
                        self.assertEqual((ctx_ps2.exception.code, ctx_ps2.exception.status_code), ("ENGINE_CONTAINER_CHECK_FAILED", 409))

                # Without engine-config or managed-engine.json, missing docker/failed ps does not block clean
                inst_clean_empty = HubInstaller(self._full_catalog_dir, self._full_pub_key, "u10001", root=work / "empty-dl-sys", execute_system=True, docker_bin="/data/docker/docker")
                with patch.object(inst_clean_empty, "_resolve_docker_bin", return_value=None):
                    inst_clean_empty._ensure_clean_targets_not_in_use("motrix", "config")

            with self.subTest("post_stop_recheck_aborts_toctou_container_in_install_and_uninstall"):
                toctou_root = work / "toctou-nas"
                HubInstaller(self._full_catalog_dir, self._full_pub_key, "u10001", root=toctou_root, execute_system=False).install("motrix")
                mx_state = toctou_root / "data/backup/plugins/motrix/state/t.json"
                mx_conf = toctou_root / "data/plugin/motrix/engine-config/aria2.conf"
                for p, content in ((mx_state, '{"ok":true}'), (mx_conf, "rpc-secret=x\n")):
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text(content, encoding="utf-8")

                for initial_active in (True, False):
                    container_appeared = [False]
                    cmds: list[list[str]] = []
                    active_state = [initial_active]

                    def _spy_cmd(cmd: list[str]) -> None:
                        cmds.append(list(cmd))
                        if cmd == ["systemctl", "stop", "motrix-web-proxy.service"]:
                            active_state[0] = False
                            container_appeared[0] = True

                    def _spy_query(subcmd: str, _unit: str) -> bool:
                        return active_state[0] if subcmd == "is-active" else True

                    inst_toctou = HubInstaller(
                        self._full_catalog_dir,
                        self._full_pub_key,
                        "u10001",
                        root=toctou_root,
                        execute_system=True,
                        engine_container_checker=lambda pid: (
                            container_appeared[0],
                            f"检测到受管下载引擎容器 xiaomi-hub-{pid} 仍存在" if container_appeared[0] else "",
                        ),
                    )
                    with (
                        patch.object(inst_toctou, "_run_cmd", side_effect=_spy_cmd),
                        patch.object(inst_toctou, "_run_cmd_best_effort", side_effect=lambda c: cmds.append(list(c))),
                        patch.object(inst_toctou, "_unit_query", side_effect=_spy_query),
                    ):
                        with self.assertRaises(HubError) as ctx_un:
                            inst_toctou.uninstall("motrix", clean_mode="config")
                    self.assertEqual((ctx_un.exception.code, ctx_un.exception.status_code), ("ENGINE_CONTAINER_EXISTS", 409))
                    self.assertNotIn(["systemctl", "disable", "--now", "motrix-web-proxy.service"], cmds)
                    if initial_active:
                        self.assertIn(["systemctl", "restart", "motrix-web-proxy.service"], cmds)
                    else:
                        self.assertNotIn(["systemctl", "restart", "motrix-web-proxy.service"], cmds)
                    self.assertTrue((toctou_root / "etc/systemd/system/motrix-web-proxy.service").is_file())
                    self.assertEqual(mx_state.read_text(encoding="utf-8"), '{"ok":true}')
                    self.assertEqual(mx_conf.read_text(encoding="utf-8"), "rpc-secret=x\n")

                # install(..., clean_mode="config") post-stop recheck aborts & rolls back service
                install_appeared = [False]
                install_cmds: list[list[str]] = []

                def _spy_install_cmd(cmd: list[str]) -> None:
                    install_cmds.append(list(cmd))
                    if cmd == ["systemctl", "stop", "motrix-web-proxy.service"]:
                        install_appeared[0] = True

                inst_race = HubInstaller(
                    self._full_catalog_dir,
                    self._full_pub_key,
                    "u10001",
                    root=toctou_root,
                    execute_system=True,
                    engine_container_checker=lambda pid: (
                        install_appeared[0],
                        f"检测到受管下载引擎容器 xiaomi-hub-{pid} 仍存在" if install_appeared[0] else "",
                    ),
                )
                with (
                    patch.object(inst_race, "_run_cmd", side_effect=_spy_install_cmd),
                    patch.object(inst_race, "_run_cmd_best_effort", side_effect=lambda c: install_cmds.append(list(c))),
                    patch.object(inst_race, "_unit_query", side_effect=lambda sub, _u: sub == "is-enabled"),
                ):
                    with self.assertRaises(HubError) as ctx_in:
                        inst_race.install("motrix", clean_mode="config")
                self.assertEqual((ctx_in.exception.code, ctx_in.exception.status_code), ("ENGINE_CONTAINER_EXISTS", 409))
                self.assertIn(["systemctl", "restart", "motrix-web-proxy.service"], install_cmds)
                self.assertEqual(mx_state.read_text(encoding="utf-8"), '{"ok":true}')
                self.assertEqual(mx_conf.read_text(encoding="utf-8"), "rpc-secret=x\n")

    def test_native_projection_lifecycle_plugin_info_storage_and_clear_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            nas_root = work / "nas"
            (nas_root / "nas/pool0/u10001/data/huge-cloud").mkdir(parents=True)
            # Large pool file must NEVER be counted in plugin storage breakdown
            (nas_root / "nas/pool0/u10001/data/huge-cloud/movie.bin").write_bytes(b"X" * 5_000_000)

            inst = HubInstaller(
                self._full_catalog_dir,
                self._full_pub_key,
                "u10001",
                root=nas_root,
                execute_system=False,
                container_storage_inspector=lambda pid: (
                    {
                        "present": True,
                        "name": f"xiaomi-hub-{pid}",
                        "state": "running",
                        "status": "Up 2 hours",
                        "sizeText": "18.4MB (virtual 210MB)",
                        "note": "该受管下载引擎容器归属本插件管理",
                    }
                    if pid == "qbittorrent"
                    else None
                ),
            )
            inst.install("dockerctl")
            inst.install("qbittorrent")

            with self.subTest("default_unprojected_toggle_upgrade_restore_and_uninstall"):
                self.assertEqual(json.loads(inst.native_projections_file.read_text(encoding="utf-8")), {})
                dk_pkg = next(p for p in inst.catalog_status()["packages"] if p["id"] == "dockerctl")
                self.assertEqual((dk_pkg["nativeProjected"], dk_pkg["nativeProjectionAvailable"], dk_pkg["nativeProjectionKey"]), (False, True, None))

                with patch.object(inst, "sync_native_projections", side_effect=OSError("write failed")):
                    with self.assertRaises(OSError):
                        inst.set_native_projection("dockerctl", enabled=True)
                self.assertFalse(inst.list_native_projections()["dockerctl"]["nativeProjected"])
                self.assertEqual(json.loads(inst.native_projections_file.read_text(encoding="utf-8")), {})

                res_pin = inst.set_native_projection("dockerctl", enabled=True)
                self.assertEqual((res_pin["nativeProjected"], res_pin["nativeProjectionKey"]), (True, "xmhubdockerctl"))
                proj_doc = json.loads(inst.native_projections_file.read_text(encoding="utf-8"))
                self.assertIn("xmhubdockerctl", proj_doc)
                self.assertEqual(proj_doc["xmhubdockerctl"]["icon"], f"/icon/dockerctl.icon?v={dk_pkg['version']}")

                # Upgrade an already pinned installation that still has the old public key.
                old_descriptor = proj_doc["xmhubdockerctl"]
                old_descriptor["info"]["plugin"] = "xmhub_dockerctl"
                old_descriptor["icon"] = "/icon/dockerctl.icon"
                inst.native_projections_file.write_text(json.dumps({"xmhub_dockerctl": old_descriptor}), encoding="utf-8")
                inst.install("dockerctl", clean_mode="none")
                dk_after_upg = next(p for p in inst.catalog_status()["packages"] if p["id"] == "dockerctl")
                self.assertTrue(dk_after_upg["nativeProjected"])
                upgraded = json.loads(inst.native_projections_file.read_text(encoding="utf-8"))
                self.assertEqual(set(upgraded), {"xmhubdockerctl"})
                self.assertEqual(upgraded["xmhubdockerctl"]["info"]["id"], old_descriptor["info"]["id"])
                self.assertEqual(upgraded["xmhubdockerctl"]["icon"], f"/icon/dockerctl.icon?v={dk_after_upg['version']}")

                # Simulate reboot icon loss and restore_managed regeneration
                icon_file = nas_root / "data/plugin/www/icon/dockerctl.icon"
                icon_file.unlink()
                inst.native_projections_file.write_text("{}", encoding="utf-8")
                self.assertTrue(inst.restore_managed()["ok"])
                self.assertTrue(icon_file.is_file())
                self.assertIn("xmhubdockerctl", json.loads(inst.native_projections_file.read_text(encoding="utf-8")))

                # CLI projection & info
                cli_list = io.StringIO()
                with patch("sys.stdout", cli_list):
                    rc_l = hub_cli.main([
                        "--catalog-dir", str(self._full_catalog_dir),
                        "--public-key", str(self._full_pub_key),
                        "--user-id", "u10001", "--root", str(nas_root), "--no-system",
                        "projection", "list",
                    ])
                self.assertEqual(rc_l, 0)
                self.assertTrue(json.loads(cli_list.getvalue())["projections"]["dockerctl"]["nativeProjected"])
                rc_dis = hub_cli.main([
                    "--catalog-dir", str(self._full_catalog_dir),
                    "--public-key", str(self._full_pub_key),
                    "--user-id", "u10001", "--root", str(nas_root), "--no-system",
                    "projection", "disable", "dockerctl",
                ])
                self.assertEqual(rc_dis, 0)
                self.assertEqual(json.loads(inst.native_projections_file.read_text(encoding="utf-8")), {})

                inst.set_native_projection("dockerctl", enabled=True)
                inst.install("dockerctl", clean_mode="config")
                self.assertEqual(json.loads(inst.native_projections_file.read_text(encoding="utf-8")), {})

                inst.set_native_projection("dockerctl", enabled=True)
                inst.uninstall("dockerctl")
                self.assertEqual(json.loads(inst.native_projections_file.read_text(encoding="utf-8")), {})

            with self.subTest("android_style_storage_breakdown_clear_cache_and_external_isolation"):
                inst.install("dockerctl")
                dk_rel_cache = next((nas_root / "data/plugin/dockerctl/releases").iterdir()) / "runtime/__pycache__"
                dk_rel_cache.mkdir(parents=True, exist_ok=True)
                (dk_rel_cache / "srv.pyc").write_bytes(b"C" * 1234)
                dk_state_dir = nas_root / "data/backup/plugins/dockerctl/state"
                (dk_state_dir / "cache").mkdir(parents=True, exist_ok=True)
                (dk_state_dir / "cache/probe.bin").write_bytes(b"P" * 500)
                active_tmp = dk_state_dir / ".active.tmp"
                active_tmp.write_bytes(b"A" * 150)
                stale_tmp = dk_state_dir / "transient.tmp"
                stale_tmp.write_bytes(b"T" * 200)
                old_ts = time.time() - 7200
                os.utime(stale_tmp, (old_ts, old_ts))
                (dk_state_dir / "settings.json").write_bytes(b"{}" * 50)
                nested_data = dk_state_dir / "profiles/cache"
                nested_data.mkdir(parents=True)
                (nested_data / "saved").write_bytes(b"P" * 42)
                dk_cmp = nas_root / "data/backup/plugins/dockerctl/compose/demo"
                dk_cmp.mkdir(parents=True, exist_ok=True)
                (dk_cmp / "compose.yaml").write_bytes(b"Y" * 300)
                dk_bin = nas_root / "data/plugin/dockerctl/bin"
                dk_bin.mkdir(parents=True, exist_ok=True)
                (dk_bin / "docker-compose").write_bytes(b"B" * 400)

                dk_info = inst.plugin_info("dockerctl")
                self.assertIsNone(dk_info["storage"]["managedContainer"])
                self.assertEqual(dk_info["storage"]["cacheBytes"], 1234 + 500 + 200)
                self.assertNotIn("/data/backup/plugins/dockerctl/state/.active.tmp", dk_info["storage"]["cachePaths"])
                self.assertIn("/data/backup/plugins/dockerctl/state/transient.tmp", dk_info["storage"]["cachePaths"])
                self.assertIn("/data/plugin/dockerctl/bin", dk_info["storage"]["dataPaths"])
                self.assertNotIn("/data/plugin/dockerctl/bin", dk_info["storage"]["appPaths"])
                self.assertEqual(dk_info["storage"]["dataBytes"], 100 + 150 + 300 + 400 + 42)
                self.assertGreater(dk_info["storage"]["appBytes"], 0)
                self.assertLess(dk_info["storage"]["totalBytes"], 5_000_000)

                cleared = inst.clear_plugin_cache("dockerctl")
                self.assertEqual((cleared["ok"], cleared["freedBytes"]), (True, 1934))
                self.assertIn("/data/backup/plugins/dockerctl/state/transient.tmp", cleared["removedPaths"])
                self.assertNotIn("/data/backup/plugins/dockerctl/state/.active.tmp", cleared["removedPaths"])
                self.assertTrue(active_tmp.is_file())
                self.assertFalse(stale_tmp.exists())
                self.assertEqual(cleared["plugin"]["storage"]["cacheBytes"], 0)
                self.assertTrue((dk_state_dir / "settings.json").is_file())
                self.assertTrue((dk_cmp / "compose.yaml").is_file())
                self.assertTrue((dk_bin / "docker-compose").is_file())
                self.assertTrue((inst.ui_cache_dir / "dockerctl/index.html").is_file())

                os.utime(active_tmp, (old_ts, old_ts))
                self.assertEqual(inst.plugin_info("dockerctl")["storage"]["cacheBytes"], 150)
                cleared_aged = inst.clear_plugin_cache("dockerctl")
                self.assertEqual((cleared_aged["ok"], cleared_aged["freedBytes"]), (True, 150))
                self.assertIn("/data/backup/plugins/dockerctl/state/.active.tmp", cleared_aged["removedPaths"])
                self.assertFalse(active_tmp.exists())

                raced_tmp = dk_state_dir / "raced.tmp"
                raced_tmp.write_bytes(b"R" * 90)
                os.utime(raced_tmp, (old_ts, old_ts))
                orig_verify_clean = inst._verify_safe_clean_target

                def _refresh_before_delete(posix_p: str) -> Path:
                    verified = orig_verify_clean(posix_p)
                    if posix_p.endswith("/raced.tmp"):
                        os.utime(verified, None)
                    return verified

                with patch.object(inst, "_verify_safe_clean_target", side_effect=_refresh_before_delete):
                    cleared_raced = inst.clear_plugin_cache("dockerctl")
                self.assertEqual((cleared_raced["ok"], cleared_raced["freedBytes"], cleared_raced["removedPaths"]), (True, 0, []))
                self.assertTrue(raced_tmp.is_file())

                engine_data = nas_root / "data/plugin/qbittorrent/engine-config/__pycache__"
                engine_data.mkdir(parents=True)
                saved = engine_data / "saved"
                saved.write_bytes(b"keep")
                qb_info = inst.plugin_info("qbittorrent")
                self.assertTrue(qb_info["storage"]["managedContainer"]["present"])
                self.assertEqual(qb_info["storage"]["managedContainer"]["name"], "xiaomi-hub-qbittorrent")
                self.assertEqual(inst.clear_plugin_cache("qbittorrent")["freedBytes"], 0)
                self.assertEqual(saved.read_bytes(), b"keep")

                with (
                    patch.object(inst, "_container_storage_inspector", None),
                    patch.object(inst, "execute_system", True),
                    patch.object(inst, "_resolve_docker_bin", return_value="docker"),
                    patch("hub.installer.subprocess.run", return_value=subprocess.CompletedProcess([], 0, "")) as ps,
                ):
                    self.assertFalse(inst._inspect_managed_container_storage("qbittorrent")["present"])
                    args = ps.call_args.args[0]
                    filters = {args[i + 1] for i, arg in enumerate(args) if arg == "--filter"}
                    self.assertEqual(filters, {
                        "name=^/xiaomi-hub-qbittorrent$",
                        "label=com.xiaomi-nas-plugin-hub.managed=true",
                        "label=com.xiaomi-nas-plugin-hub.provider=qbittorrent",
                    })

                # External plugin read-only behavior
                reg_doc = inst.registry.load()
                reg_doc["webdav"] = {"status": "running", "info": {"plugin": "webdav", "name": "External WebDAV", "version": "0.1.0"}}
                inst.registry.registry_path.write_text(json.dumps(reg_doc), encoding="utf-8")
                wd_info = inst.plugin_info("webdav")
                self.assertEqual((wd_info["status"], wd_info["managed"], wd_info["storage"], wd_info["canClearCache"]), ("external", False, None, False))
                with self.assertRaises(HubError) as ctx_ext:
                    inst.clear_plugin_cache("webdav")
                self.assertEqual(ctx_ext.exception.code, "PLUGIN_NOT_MANAGED")
                with self.assertRaises(HubError) as ctx_proj:
                    inst.set_native_projection("webdav", enabled=True)
                self.assertEqual(ctx_proj.exception.code, "PLUGIN_NOT_INSTALLED")

            with self.subTest("entry_missing_projection_consistency"):
                self.assertFalse(inst.community_only)
                inst.registry.remove_plugin("dockerctl")
                dk_em = next(p for p in inst.catalog_status()["packages"] if p["id"] == "dockerctl")
                self.assertEqual(dk_em["status"], "entry_missing")
                self.assertIsNone(dk_em["entryUrl"])
                self.assertTrue(dk_em["nativeProjectionAvailable"])
                self.assertTrue(inst.list_native_projections()["dockerctl"]["supported"])

                res_em = inst.set_native_projection("dockerctl", enabled=True)
                self.assertEqual((res_em["ok"], res_em["nativeProjected"], res_em["nativeProjectionKey"]), (True, True, "xmhubdockerctl"))
                dk_em_after = next(p for p in inst.catalog_status()["packages"] if p["id"] == "dockerctl")
                self.assertEqual(
                    (dk_em_after["status"], dk_em_after["entryUrl"], dk_em_after["nativeProjectionAvailable"], dk_em_after["nativeProjected"], dk_em_after["nativeProjectionKey"]),
                    ("entry_missing", None, True, True, "xmhubdockerctl"),
                )
                dk_info_em = inst.plugin_info("dockerctl")
                self.assertEqual(
                    (dk_info_em["status"], dk_info_em["nativeProjectionAvailable"], dk_info_em["nativeProjected"], dk_info_em["nativeProjectionKey"]),
                    ("entry_missing", True, True, "xmhubdockerctl"),
                )
                self.assertIn("xmhubdockerctl", json.loads(inst.native_projections_file.read_text(encoding="utf-8")))

    def test_catalog_status_official_apps_monitoring_and_uninstalled_filtering(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            nas_root = work / "nas-official"
            reg_path = nas_root / "data/plugin/u10001.list"
            reg_path.parent.mkdir(parents=True, exist_ok=True)
            reg_path.write_text(
                json.dumps(
                    {
                        "xunlei": {"status": "running", "install": True, "enable": False, "info": {"id": 1001, "name": "迅雷下载", "version": "3.18.2", "system": True}},
                        "baidupan": {"status": "stopped", "install": True, "enable": True, "info": {"id": 1002, "name": "百度网盘", "version": "2.4.0", "system": False}},
                        "photo_sync": {"status": "", "install": True, "info": {"id": 1003, "name": "相册助手"}},
                        "disabled_tool": {"status": "disabled", "install": True, "enable": False, "info": {"id": 1004, "name": "已停用组件"}},
                        "opt_false": {"status": "running", "install": False, "info": {"id": 1005, "name": "未装布尔"}},
                        "opt_zero": {"status": "stopped", "install": 0, "info": {"id": 1006, "name": "未装数字"}},
                        "opt_status_uninst": {"status": "uninstalled", "info": {"id": 1007, "name": "已卸载状态"}},
                        "opt_status_not": {"status": "not_installed", "info": {"id": 1008, "name": "未安装状态"}},
                        "opt_status_offline": {"status": "uninstall_offline", "info": {"id": 1009, "name": "离线卸载"}},
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            inst = HubInstaller(self._full_catalog_dir, self._full_pub_key, user_id="u10001", root=nas_root, execute_system=False)
            official = {item["id"]: item for item in inst.catalog_status()["officialApps"]}
            self.assertEqual(set(official.keys()), {"xunlei", "baidupan", "photo_sync", "disabled_tool"})
            self.assertEqual((official["xunlei"]["healthy"], official["xunlei"]["status"], official["xunlei"]["version"], official["xunlei"]["system"]), (True, "running", "3.18.2", True))
            self.assertEqual((official["baidupan"]["healthy"], official["baidupan"]["status"], official["baidupan"]["system"]), (False, "stopped", False))
            self.assertEqual((official["photo_sync"]["healthy"], official["photo_sync"]["status"], official["photo_sync"]["system"]), (False, "unknown", False))
            self.assertEqual((official["disabled_tool"]["healthy"], official["disabled_tool"]["status"], official["disabled_tool"]["system"]), (False, "disabled", False))


class HubExternalAndEntryMissingTest(unittest.TestCase):
    """Pillow-free tests for external overwrite protection, entryUrl safety, and community_only repair detection."""

    def test_external_entry_url_sanitization_lan_hiding_and_install_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            cat_dir, pub_key, _ = build_sample_catalog(
                work, "webdav", "0.1.0", 12011, 19011, first_party_socket_bridge=True
            )
            nas_root = work / "nas"
            inst = HubInstaller(cat_dir, pub_key, user_id="u10001", root=nas_root, execute_system=False)
            inst.hub_root.mkdir(parents=True, exist_ok=True)
            (inst.hub_root / "native-access.json").write_text(
                json.dumps({"user_id": "u10001", "allowed_users": ["u10001"]}), encoding="utf-8"
            )
            self.assertTrue(inst.community_only)

            reg_path = nas_root / "data/plugin/u10001.list"
            reg_path.parent.mkdir(parents=True, exist_ok=True)
            original_entry = {
                "status": "running",
                "install": True,
                "enable": True,
                "info": {"plugin": "webdav", "name": "External Bridge App", "id": 12011, "version": "0.0.9"},
                "frontend": {"url": "/plugin/{uid}/webdav/custom/"},
            }
            reg_path.write_text(
                json.dumps(
                    {
                        "webdav": original_entry,
                        "mi_system_tool": {"status": "running", "install": True, "info": {"id": 1001, "name": "内置服务", "system": True}},
                        "third_party_tool": {"status": "running", "install": True, "info": {"id": 1002, "name": "第三方工具", "system": False}},
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            catalog_res = inst.catalog_status()
            official_map = {item["id"]: item for item in catalog_res["officialApps"]}
            self.assertEqual(official_map["mi_system_tool"]["system"], True)
            self.assertEqual(official_map["third_party_tool"]["system"], False)
            native_pkg = next(p for p in catalog_res["packages"] if p["id"] == "webdav")
            self.assertEqual(native_pkg["status"], "external")
            self.assertFalse(native_pkg["managed"])
            self.assertEqual(native_pkg["entryUrl"], "/plugin/10001/webdav/custom/")
            self.assertNotIn("/pluginhub/apps/", native_pkg["entryUrl"])

            for prefix in ("", "/"):
                lan_pkg = next(p for p in inst.catalog_status(market_prefix=prefix)["packages"] if p["id"] == "webdav")
                self.assertEqual(lan_pkg["status"], "external")
                self.assertIsNone(lan_pkg["entryUrl"])

            info = inst.plugin_info("webdav")
            self.assertEqual((info["status"], info["managed"]), ("external", False))

            with self.assertRaises(HubError) as ctx:
                inst.install("webdav")
            self.assertEqual((ctx.exception.code, ctx.exception.status_code), ("PLUGIN_RESOURCE_CONFLICT", 409))
            self.assertEqual(inst.registry.load()["webdav"], original_entry)

            for unsafe_url in (
                "https://evil.example/webdav",
                "//evil.example/webdav",
                "/plugin/../etc/passwd",
                "javascript:alert(1)",
                "/\\evil",
            ):
                bad_entry = json.loads(json.dumps(original_entry))
                bad_entry["frontend"] = {"url": unsafe_url}
                reg_path.write_text(json.dumps({"webdav": bad_entry}, ensure_ascii=False), encoding="utf-8")
                pkg_fallback = next(p for p in inst.catalog_status()["packages"] if p["id"] == "webdav")
                self.assertEqual(pkg_fallback["status"], "external")
                self.assertEqual(pkg_fallback["entryUrl"], "/plugin/10001/webdav/", unsafe_url)

            # A registry record explicitly flagged uninstalled must not block installation as external.
            uninstalled_entry = json.loads(json.dumps(original_entry))
            uninstalled_entry["status"] = "not_installed"
            uninstalled_entry["install"] = False
            reg_path.write_text(json.dumps({"webdav": uninstalled_entry}, ensure_ascii=False), encoding="utf-8")
            pkg_not_installed = next(p for p in inst.catalog_status()["packages"] if p["id"] == "webdav")
            self.assertEqual(pkg_not_installed["status"], "not_installed")
            self.assertTrue(inst.install("webdav")["ok"])
            pkg_after = next(p for p in inst.catalog_status()["packages"] if p["id"] == "webdav")
            self.assertEqual(pkg_after["status"], "installed")

    def test_community_only_missing_deployment_files_and_redeploy_repair(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            cat_dir, pub_key, _ = build_sample_catalog(
                work, "dockerctl", "0.1.0", 12012, 19012, first_party_socket_bridge=True
            )
            nas_root = work / "nas"
            inst = HubInstaller(cat_dir, pub_key, user_id="u10001", root=nas_root, execute_system=False)
            self.assertFalse(inst.community_only)

            # Legacy non-community_only mode preserves registry-missing entry_missing behavior.
            self.assertTrue(inst.install("dockerctl")["ok"])
            self.assertEqual(next(p for p in inst.catalog_status()["packages"] if p["id"] == "dockerctl")["status"], "installed")
            inst.registry.remove_plugin("dockerctl")
            legacy_em = next(p for p in inst.catalog_status()["packages"] if p["id"] == "dockerctl")
            self.assertEqual(
                (legacy_em["status"], legacy_em["statusLabel"], legacy_em["entryUrl"]),
                ("entry_missing", "客户端入口已移除", None),
            )
            self.assertEqual(inst.plugin_info("dockerctl")["statusLabel"], "客户端入口已移除")
            self.assertTrue(inst.install("dockerctl")["ok"])

            # Modern community_only mode detects missing current dir (or broken symlink) and systemd unit.
            inst.registry.remove_plugin("dockerctl")
            inst.hub_root.mkdir(parents=True, exist_ok=True)
            (inst.hub_root / "native-access.json").write_text(
                json.dumps({"user_id": "u10001", "allowed_users": ["u10001"]}), encoding="utf-8"
            )
            self.assertTrue(inst.community_only)

            ok_pkg = next(p for p in inst.catalog_status()["packages"] if p["id"] == "dockerctl")
            self.assertEqual(ok_pkg["status"], "installed")
            self.assertEqual(ok_pkg["entryUrl"], "/plugin/10001/pluginhub/apps/dockerctl/index.html#/")

            current_path = nas_root / "data/plugin/dockerctl/current"
            installer_mod._remove_path(current_path)
            missing_dir_pkg = next(p for p in inst.catalog_status()["packages"] if p["id"] == "dockerctl")
            self.assertEqual(
                (missing_dir_pkg["status"], missing_dir_pkg["statusLabel"], missing_dir_pkg["entryUrl"], missing_dir_pkg["managed"]),
                ("entry_missing", "部署文件缺失", None, True),
            )
            self.assertEqual(
                (inst.plugin_info("dockerctl")["status"], inst.plugin_info("dockerctl")["statusLabel"]),
                ("entry_missing", "部署文件缺失"),
            )
            self.assertTrue(inst.install("dockerctl")["ok"])
            repaired_pkg = next(p for p in inst.catalog_status()["packages"] if p["id"] == "dockerctl")
            self.assertEqual(
                (repaired_pkg["status"], repaired_pkg["entryUrl"]),
                ("installed", "/plugin/10001/pluginhub/apps/dockerctl/index.html#/"),
            )

            if os.name == "posix":
                installer_mod._remove_path(current_path)
                current_path.symlink_to(work / "non-existent-release-target")
                broken_sym_pkg = next(p for p in inst.catalog_status()["packages"] if p["id"] == "dockerctl")
                self.assertEqual(
                    (broken_sym_pkg["status"], broken_sym_pkg["statusLabel"], broken_sym_pkg["entryUrl"]),
                    ("entry_missing", "部署文件缺失", None),
                )
                self.assertTrue(inst.install("dockerctl")["ok"])
                self.assertEqual(next(p for p in inst.catalog_status()["packages"] if p["id"] == "dockerctl")["status"], "installed")

            service_path = nas_root / "etc/systemd/system/xiaomi-dockerctl.service"
            installer_mod._remove_path(service_path)
            missing_svc_pkg = next(p for p in inst.catalog_status()["packages"] if p["id"] == "dockerctl")
            self.assertEqual(
                (missing_svc_pkg["status"], missing_svc_pkg["statusLabel"], missing_svc_pkg["entryUrl"]),
                ("entry_missing", "部署文件缺失", None),
            )
            self.assertTrue(inst.install("dockerctl")["ok"])
            self.assertTrue(service_path.is_file())
            self.assertEqual(next(p for p in inst.catalog_status()["packages"] if p["id"] == "dockerctl")["status"], "installed")


class HubInstallerLoggingCleanupTest(unittest.TestCase):
    """Verify plugin uninstall & clean-data log retention/removal contracts without PIL full catalog."""

    def test_managed_unit_log_settings_injection_preserves_explicit_log_environment(self) -> None:
        unit = "[Service]\nEnvironment=XMHUB_LOG_DIR=/custom/logs\nExecStart=/example\n"
        injected = installer_mod._inject_plugin_log_dir_env("dockerctl", unit)
        self.assertIn("Environment=XMHUB_LOG_SETTINGS_FILE=/data/plugin/plugin-hub/security/log-settings.json", injected)
        self.assertEqual(injected.count("XMHUB_LOG_DIR="), 1)
        self.assertIn("XMHUB_LOG_DIR=/custom/logs", injected)
        self.assertEqual(installer_mod._inject_plugin_log_dir_env("dockerctl", injected), injected)
        self.assertEqual(installer_mod._inject_plugin_log_dir_env("external", unit), unit)
        explicit = unit + "Environment=XMHUB_LOG_SETTINGS_FILE=/custom/settings.json\n"
        self.assertEqual(installer_mod._inject_plugin_log_dir_env("dockerctl", explicit), explicit)

    def test_uninstall_and_clean_uninstalled_data_log_cleanup_tiers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            cat_dir, pub_key, _fp = build_sample_catalog(work / "sample", plugin_id="dockerctl", version="1.0.0")
            root = work / "nas"
            root.mkdir()
            logs_dir = root / "data/plugin/plugin-hub/logs"
            logs_dir.mkdir(parents=True, exist_ok=True)
            inst = HubInstaller(
                catalog_dir=cat_dir,
                public_key=pub_key,
                user_id="u10001",
                root=root,
                execute_system=False,
            )

            # 1. clean_mode="none" and "config" preserve dockerctl.log* and keep cleanedPaths contract intact
            for mode in ("none", "config"):
                inst.install("dockerctl")
                unit_text = (root / "etc/systemd/system/xiaomi-dockerctl.service").read_text(encoding="utf-8")
                self.assertIn("Environment=XMHUB_LOG_DIR=/data/plugin/plugin-hub/logs", unit_text)
                self.assertIn("Environment=XMHUB_LOG_SETTINGS_FILE=/data/plugin/plugin-hub/security/log-settings.json", unit_text)
                (logs_dir / "dockerctl.log").write_text("warn line\n", encoding="utf-8")
                (logs_dir / "dockerctl.log.1").write_text("old warn\n", encoding="utf-8")
                (logs_dir / "hub.log").write_text("hub line\n", encoding="utf-8")
                res = inst.uninstall("dockerctl", clean_mode=mode)
                self.assertTrue(res["ok"])
                self.assertFalse(any("dockerctl.log" in p for p in res["cleanedPaths"]))
                self.assertTrue((logs_dir / "dockerctl.log").is_file())
                self.assertTrue((logs_dir / "dockerctl.log.1").is_file())
                self.assertTrue((logs_dir / "hub.log").is_file())

            # 2. clean_mode="all" on uninstall deletes dockerctl.log* while preserving hub.log
            inst.install("dockerctl")
            res_all = inst.uninstall("dockerctl", clean_mode="all")
            self.assertTrue(res_all["ok"])
            self.assertFalse((logs_dir / "dockerctl.log").exists())
            self.assertFalse((logs_dir / "dockerctl.log.1").exists())
            self.assertTrue((logs_dir / "hub.log").is_file())
            self.assertFalse(any("dockerctl.log" in p for p in res_all["cleanedPaths"]))

            # 3. clean_uninstalled_data(clean_mode="all") also deletes leftover dockerctl.log*
            (logs_dir / "dockerctl.log").write_text("residual warn\n", encoding="utf-8")
            (logs_dir / "dockerctl.log.1").write_text("residual old\n", encoding="utf-8")
            clean_res = inst.clean_uninstalled_data("dockerctl", clean_mode="all")
            self.assertTrue(clean_res["ok"])
            self.assertFalse((logs_dir / "dockerctl.log").exists())
            self.assertFalse((logs_dir / "dockerctl.log.1").exists())
            self.assertTrue((logs_dir / "hub.log").is_file())
            # A residual plugin cleanup must not remove the Hub log.
            inst.clean_uninstalled_data("hub", clean_mode="all")
            self.assertTrue((logs_dir / "hub.log").is_file())

    def test_run_cmd_resolves_nginx_and_wraps_oserror(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            cat_dir = work / "catalog"
            cat_dir.mkdir()
            pub_key = work / "pub.pem"
            pub_key.write_text("", encoding="ascii")
            root = work / "nas"
            root.mkdir()
            inst = HubInstaller(
                cat_dir,
                pub_key,
                "u10001",
                root=root,
                execute_system=True,
            )
            with patch.object(installer_mod, "_resolve_nginx_bin", return_value="/usr/sbin/nginx"), \
                    patch("hub.installer.subprocess.run", return_value=subprocess.CompletedProcess(["/usr/sbin/nginx", "-t"], 0, stdout="", stderr="")) as mock_run:
                inst._run_cmd(["nginx", "-t"])
            self.assertEqual(mock_run.call_args.args[0], ["/usr/sbin/nginx", "-t"])

            with patch.object(installer_mod, "_resolve_nginx_bin", return_value="nginx"), \
                    patch("hub.installer.subprocess.run", side_effect=FileNotFoundError(2, "No such file or directory", "nginx")):
                with self.assertRaises(HubError) as exc_ctx:
                    inst._run_cmd(["nginx", "-t"])
            self.assertIn("nginx failed:", str(exc_ctx.exception))

    def test_catalog_status_batches_service_checks_and_control_plugin_service(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            cat_dir, pub_key, _fp = build_sample_catalog(work / "sample", plugin_id="dockerctl", version="1.0.0")
            root = work / "nas"
            root.mkdir()
            inst = HubInstaller(
                catalog_dir=cat_dir,
                public_key=pub_key,
                user_id="u10001",
                root=root,
                execute_system=False,
            )
            self.assertTrue(inst.install("dockerctl")["ok"])
            # Add a second managed plugin state to verify batching across multiple managed plugins
            second_manifest = json.loads((inst.state_dir / "dockerctl.json").read_text(encoding="utf-8"))
            second_manifest["id"] = "webdav"
            second_manifest["manifest"]["id"] = "webdav"
            second_manifest["manifest"]["pluginId"] = 11009
            second_manifest["manifest"]["port"] = 18120
            second_manifest["manifest"]["name"] = "WebDAV"
            second_manifest["manifest"]["service"] = "xiaomi-webdav.service"
            second_manifest["manifest"]["paths"]["uiKey"] = "webdav"
            (inst.state_dir / "webdav.json").write_text(json.dumps(second_manifest), encoding="utf-8")
            inst.registry.publish_plugin(second_manifest["manifest"], "u10001", remove=False, expected=None)

            # 1. Batched systemctl is-active runs once for all managed plugins
            inst.execute_system = True
            seen_cmds: list[list[str]] = []

            def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
                seen_cmds.append(list(cmd))
                if cmd[:2] == ["systemctl", "is-active"]:
                    units = cmd[2:]
                    mapping = {
                        "xiaomi-dockerctl.service": "active",
                        "xiaomi-webdav.service": "failed",
                    }
                    lines = [mapping.get(u, "inactive") for u in units]
                    rc = 0 if all(v == "active" for v in lines) else 3
                    return subprocess.CompletedProcess(cmd, rc, stdout="\n".join(lines) + "\n", stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with patch("hub.installer.subprocess.run", side_effect=fake_run):
                cat = inst.catalog_status()
            is_active_calls = [c for c in seen_cmds if c[:2] == ["systemctl", "is-active"]]
            self.assertEqual(len(is_active_calls), 1)
            self.assertEqual(set(is_active_calls[0][2:]), {"xiaomi-dockerctl.service", "xiaomi-webdav.service"})
            pkg_by_id = {p["id"]: p for p in cat["packages"]}
            self.assertEqual(pkg_by_id["dockerctl"]["serviceStatus"], "active")
            self.assertEqual(pkg_by_id["webdav"]["serviceStatus"], "failed")

            # 2. Timeout falls back cleanly to unknown without raising
            with patch("hub.installer.subprocess.run", side_effect=subprocess.TimeoutExpired(["systemctl"], 3.0)):
                cat_timeout = inst.catalog_status(verified_catalog={"schemaVersion": 1, "packages": []})
            pkg_timeout = {p["id"]: p for p in cat_timeout["packages"]}
            self.assertEqual(pkg_timeout["dockerctl"]["serviceStatus"], "unknown")
            self.assertEqual(pkg_timeout["webdav"]["serviceStatus"], "unknown")

            # 3. control_plugin_service executes start/stop/restart without disable and returns refreshed status
            ctrl_cmds: list[list[str]] = []
            state_map = {"xiaomi-dockerctl.service": "active"}

            def fake_ctrl(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
                ctrl_cmds.append(list(cmd))
                if cmd[:2] == ["systemctl", "stop"]:
                    state_map[cmd[2]] = "inactive"
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                if cmd[:2] in (["systemctl", "start"], ["systemctl", "restart"]):
                    state_map[cmd[2]] = "active"
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                if cmd[:2] == ["systemctl", "is-active"]:
                    val = state_map.get(cmd[2], "unknown")
                    return subprocess.CompletedProcess(cmd, 0 if val == "active" else 3, stdout=f"{val}\n", stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with patch("hub.installer.subprocess.run", side_effect=fake_ctrl):
                stop_res = inst.control_plugin_service("dockerctl", "stop")
                start_res = inst.control_plugin_service("dockerctl", "start")
                restart_res = inst.control_plugin_service("dockerctl", "restart")
            self.assertEqual(stop_res["serviceStatus"], "inactive")
            self.assertEqual(start_res["serviceStatus"], "active")
            self.assertEqual(restart_res["serviceStatus"], "active")
            self.assertIn(["systemctl", "stop", "xiaomi-dockerctl.service"], ctrl_cmds)
            self.assertIn(["systemctl", "start", "xiaomi-dockerctl.service"], ctrl_cmds)
            self.assertIn(["systemctl", "restart", "xiaomi-dockerctl.service"], ctrl_cmds)
            self.assertFalse(any("disable" in c for c in ctrl_cmds))

            # 4. Command failure is sanitized (no raw stderr or system paths leaked)
            with patch(
                "hub.installer.subprocess.run",
                return_value=subprocess.CompletedProcess(
                    ["systemctl", "restart", "xiaomi-dockerctl.service"],
                    1,
                    stdout="",
                    stderr="Failed to restart /etc/systemd/system/xiaomi-dockerctl.service: Unit masked",
                ),
            ):
                with self.assertRaises(HubError) as err_ctx:
                    inst.control_plugin_service("dockerctl", "restart")
            self.assertEqual(err_ctx.exception.code, "PLUGIN_SERVICE_CONTROL_FAILED")
            self.assertNotIn("/etc/systemd/system", str(err_ctx.exception))
            self.assertNotIn("Unit masked", str(err_ctx.exception))

            # 5. Unmanaged / unknown plugins are rejected
            with self.assertRaises(HubError) as unmanaged_ctx:
                inst.control_plugin_service("motrix", "start")
            self.assertEqual(unmanaged_ctx.exception.code, "PLUGIN_NOT_MANAGED")

    def test_reserved_resources_single_sourced_and_rejected_with_409_conflict(self) -> None:
        from hub import installer as installer_mod
        from hub import manifest as manifest_mod
        from hub import web_apps as web_apps_mod

        # Shared constants are single-sourced from hub.manifest.
        self.assertIs(web_apps_mod.HUB_RESERVED_PORTS, manifest_mod.HUB_RESERVED_PORTS)
        self.assertEqual(web_apps_mod.WEB_APP_ID_MIN, manifest_mod.WEB_APP_ID_MIN)
        self.assertEqual(web_apps_mod.WEB_APP_ID_MAX, manifest_mod.WEB_APP_ID_MAX)
        self.assertEqual(web_apps_mod.HUB_SELF_APP_ID, manifest_mod.HUB_SELF_APP_ID)
        self.assertIs(installer_mod.HUB_RESERVED_PORTS, manifest_mod.HUB_RESERVED_PORTS)
        self.assertIs(installer_mod.HUB_RESERVED_PLUGIN_IDS, manifest_mod.HUB_RESERVED_PLUGIN_IDS)
        self.assertIs(installer_mod.HUB_RESERVED_RELEASE_ROOTS, manifest_mod.HUB_RESERVED_RELEASE_ROOTS)

        def _ext_manifest(
            *,
            plugin_id: str = "extvalid",
            numeric_id: int = 59100,
            port: int = 19900,
            release_root: str | None = None,
        ) -> dict[str, Any]:
            return {
                "schemaVersion": 1,
                "id": plugin_id,
                "name": "Ext Valid",
                "version": "1.0.0",
                "pluginId": numeric_id,
                "port": port,
                "paths": {
                    "releaseRoot": release_root or f"/data/plugin/{plugin_id}",
                    "uiKey": plugin_id,
                    "iconName": f"{plugin_id}.icon",
                },
                "service": f"xmhub-{plugin_id}.service",
                "nginx": f"xmhub-{plugin_id}.conf",
                "healthPath": "/healthz",
                "entry": {"type": "unix-http"},
                "extension": {
                    "author": "Example",
                    "source": "https://github.com/example/ext",
                    "license": "GPL-3.0-only",
                    "minHubVersion": "1.6.0",
                    "architecture": "any",
                },
                "registry": {"frontend": {"title": "Ext Valid", "type": "url", "sortid": numeric_id}},
            }

        # Valid external manifest passes for_install=True.
        validate_manifest(_ext_manifest(), for_install=True)

        # All reserved values raise ManifestResourceConflictError at install validation time.
        for bad_kwargs in (
            {"plugin_id": "pluginhub"},
            {"plugin_id": "plugin-hub"},
            {"plugin_id": "communitystore"},
            {"plugin_id": "www"},
            {"plugin_id": "nvr"},
            {"port": 18119},
            {"port": 18443},
            {"numeric_id": 11002},
            {"numeric_id": 11101},
            {"numeric_id": 11109},
            {"numeric_id": 12001},
            {"numeric_id": 12999},
        ):
            with self.subTest(bad_kwargs=bad_kwargs):
                with self.assertRaises(manifest_mod.ManifestResourceConflictError):
                    validate_manifest(_ext_manifest(**bad_kwargs), for_install=True)

        # Non-extension with reserved releaseRoot also raises ManifestResourceConflictError.
        non_ext_reserved_root = {
            "schemaVersion": 1,
            "id": "demoapp",
            "name": "Demo App",
            "version": "1.0.0",
            "pluginId": 19100,
            "port": 19901,
            "paths": {"releaseRoot": "/data/plugin/www", "uiKey": "demoapp", "iconName": "demoapp.icon"},
            "service": "xiaomi-demoapp.service",
            "nginx": "xiaomi-demoapp.conf",
            "healthPath": "/healthz",
            "registry": {"frontend": {"title": "Demo App", "type": "url", "sortid": 19100}},
        }
        with self.assertRaises(manifest_mod.ManifestResourceConflictError):
            validate_manifest(non_ext_reserved_root, for_install=True)

        # Legacy state loading (for_install=False) remains backward compatible.
        self.assertEqual(validate_manifest(_ext_manifest(numeric_id=12001), for_install=False)["pluginId"], 12001)

        # HubInstaller maps ManifestResourceConflictError to HTTP 409 PLUGIN_RESOURCE_CONFLICT.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for idx, sample_kwargs in enumerate((
                {"plugin_id": "plugin-hub", "port": 19910},
                {"plugin_id": "demoapp", "port": 18119},
                {"plugin_id": "demoapp", "port": 18443},
            )):
                with self.subTest(installer_case=sample_kwargs):
                    catalog, key, _ = build_sample_catalog(root / f"sample-{idx}", **sample_kwargs)
                    inst = HubInstaller(catalog, key, "u10001", root=root / f"nas-{idx}", execute_system=False)
                    with self.assertRaises(HubError) as caught:
                        inst.install(sample_kwargs["plugin_id"])
                    self.assertEqual(
                        (caught.exception.code, caught.exception.status_code),
                        ("PLUGIN_RESOURCE_CONFLICT", 409),
                    )


if __name__ == "__main__":
    unittest.main()

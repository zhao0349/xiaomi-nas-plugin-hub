"""Hub installer catalog build, signing, tamper/zip-slip guards, registry coordination, and release gate tests."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import struct
import subprocess
import tempfile
import threading
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from unittest.mock import patch

from hub.installer import (
    DEFAULT_HUB_RESTORE_TEMPLATE,
    HUB_RESTORE_TEMPLATE_PATH,
    HubError,
    HubInstaller,
)
from hub.manifest import compare_semver, load_verified_catalog
from hub.registry import RegistryCoordinator, RegistryError
from hub.signing import (
    SignatureError,
    ensure_signing_key,
    extract_verified_bundle,
    public_key_der_sha256,
    sha256_digest,
    validate_rel_posix_path,
)
from scripts import verify_release
from scripts.build_catalog import ALL_PLUGIN_IDS, build_catalog, build_plugin_bundle, main as build_catalog_cli
from scripts.verify_release import VerificationError, verify_release_catalog
from tests._helpers import (
    REPO_ROOT,
    build_sample_catalog,
    full_catalog_fixture,
)
from tests.helpers.hub_core_fixtures import STANDALONE_WORKBENCH_PLUGIN_IDS


class HubInstallerCatalogTest(unittest.TestCase):
    _full_catalog_dir: Path
    _full_pub_key: Path
    _signing_key: Path

    @classmethod
    def setUpClass(cls) -> None:
        cls._full_catalog_dir, cls._full_pub_key, cls._signing_key = full_catalog_fixture()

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



if __name__ == "__main__":
    unittest.main()

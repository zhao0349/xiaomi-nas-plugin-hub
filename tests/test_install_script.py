"""Tests for the root self-contained online installer (install.sh)."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import select
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import types
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from hub import online_installer as stage2_mod
from hub.deploy import detect_owner_user_ids
from hub.installer import HubInstaller
from hub.manifest import catalog_document, copy_catalog_index
from hub.security import LanAuthManager
from hub.signing import ensure_signing_key, public_key_der_sha256, sign_detached
from hub.stable_release import build_stable_release
from hub.version import HUB_VERSION, parse_version
from scripts.build_bootstrap import BOOTSTRAP_PATHS, build_archive
from tests._helpers import build_sample_catalog


def _load_install_module() -> types.ModuleType:
    text = (REPO_ROOT / "install.sh").read_text(encoding="utf-8")
    begin = "# --- XMHUB_INSTALLER_PY_BEGIN ---"
    end = "# --- XMHUB_INSTALLER_PY_END ---"
    py_source = text.split(begin, 1)[1].split(end, 1)[0]
    mod = types.ModuleType("xmhub_install_sh")
    mod.__file__ = str(REPO_ROOT / "install.sh")
    sys.modules[mod.__name__] = mod
    exec(compile(py_source, str(REPO_ROOT / "install.sh"), "exec"), mod.__dict__)
    return mod


def _build_test_bootstrap(
    work: Path,
    version: str,
    signing_key: Path,
    catalog_dir: Path,
    fingerprint: str,
) -> tuple[Path, Path, Path, Path]:
    src_root = work / f"src-{version}"
    for rel in BOOTSTRAP_PATHS:
        src = REPO_ROOT / rel
        dst = src_root / rel
        if src.is_dir():
            shutil.copytree(
                src,
                dst,
                ignore=shutil.ignore_patterns("services", "__pycache__", "*.pyc", "*.pyo"),
            )
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
    (src_root / "hub" / "VERSION").write_text(version + "\n", encoding="ascii")

    source_tar = work / f"source-{version}.tar"
    with tarfile.open(source_tar, "w") as archive:
        for rel in BOOTSTRAP_PATHS:
            archive.add(src_root / rel, arcname=rel)

    archive_path = work / f"xmhub-bootstrap-{version}.tar.gz"
    sig_path = work / f"xmhub-bootstrap-{version}.tar.gz.sig"
    build_archive(source_tar, catalog_dir, archive_path, fingerprint)
    sign_detached(archive_path, signing_key, sig_path)

    manifest_path = work / f"hub-release-{version}.json"
    manifest_sig_path = work / f"hub-release-{version}.json.sig"
    manifest_path.write_bytes(build_stable_release(version, archive_path))
    sign_detached(manifest_path, signing_key, manifest_sig_path)
    return archive_path, sig_path, manifest_path, manifest_sig_path


def _local_deploy_runner(deploy_sh: Path, args, *, password_stdin: str | None = None):
    stage_root = deploy_sh.parents[1]
    script = (
        "import sys; "
        "sys.path[0] = sys.argv.pop(1); "
        "from hub.deploy import main; "
        "sys.exit(main())"
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-c", script, str(stage_root), *args, "--json"],
        input=f"{password_stdin}\n" if password_stdin is not None else None,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    stdout = (proc.stdout or "").strip()
    payload = json.loads(stdout.splitlines()[-1]) if stdout else {}
    if proc.returncode != 0 or payload.get("ok") is False:
        raise AssertionError(f"deploy failed: rc={proc.returncode} stdout={stdout} stderr={proc.stderr}")
    return payload


class InstallScriptTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = _load_install_module()
        cls._tmp = tempfile.TemporaryDirectory()
        work = Path(cls._tmp.name)
        cls.signing_key = work / "keys" / "official.pem"
        cls.catalog_dir, cls.pub_key, cls.fp = build_sample_catalog(
            work / "cat", version="1.0.0", signing_key=cls.signing_key,
        )
        cls.pub_pem = cls.pub_key.read_text(encoding="ascii")
        # Strip bundles/ so build_archive treats catalog as metadata-only.
        cls.meta_catalog = work / "meta-catalog"
        copy_catalog_index(cls.catalog_dir, cls.meta_catalog)

        cls.archive, cls.archive_sig, cls.manifest, cls.manifest_sig = _build_test_bootstrap(
            work, HUB_VERSION, cls.signing_key, cls.meta_catalog, cls.fp,
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def test_install_script_hygiene_and_pinned_release_key(self) -> None:
        install_sh = REPO_ROOT / "install.sh"
        raw = install_sh.read_bytes()
        self.assertNotIn(b"\r\n", raw)

        repo_pub = (REPO_ROOT / ".github/release-signing.pub").read_text(encoding="utf-8").replace("\r\n", "\n")
        self.assertEqual(self.mod.OFFICIAL_PUBLIC_KEY_PEM, repo_pub)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_pub = Path(tmp) / "pub.pem"
            tmp_pub.write_text(repo_pub, encoding="ascii")
            self.assertEqual(public_key_der_sha256(tmp_pub), self.mod.OFFICIAL_PUBLIC_KEY_SHA256)

        sh_bin = shutil.which("sh")
        if sh_bin:
            chk = subprocess.run([sh_bin, "-n", str(install_sh)], capture_output=True, text=True, check=False)
            self.assertEqual(chk.returncode, 0, chk.stderr)

    def _make_opener(self, files: dict[str, Path], *, fail_prefix: str | None = None):
        def opener(url: str, *, timeout: float = 15.0, allowed_proxy_prefixes=()):
            if fail_prefix and url.startswith(fail_prefix):
                raise urllib.error.HTTPError(url, 502, "Bad Gateway", {}, None)
            if url not in files:
                raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
            return files[url].open("rb")

        return opener

    def test_fresh_install_auto_owner_mirror_fallback_password_retry_and_cleanup(self) -> None:
        mod = self.mod
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            root = work / "nas"
            (root / "data/plugin").mkdir(parents=True)
            (root / "data/plugin/u10001.list").write_text("{}", encoding="utf-8")

            # Generate a dummy self-signed LAN certificate to verify fingerprint printing.
            cert_path = root / "data/plugin/plugin-hub/tls/lan-cert.pem"
            cert_path.parent.mkdir(parents=True)
            key_tmp = work / "lan-key.pem"
            subprocess.run(
                [
                    mod.find_openssl(), "req", "-x509", "-newkey", "ec",
                    "-pkeyopt", "ec_paramgen_curve:prime256v1",
                    "-keyout", str(key_tmp), "-out", str(cert_path),
                    "-days", "1", "-nodes", "-subj", "/CN=127.0.0.1",
                ],
                check=True,
                capture_output=True,
            )

            tag = f"v{HUB_VERSION}"
            files = {
                f"{mod.GITHUB_RAW_CATALOG}/catalog.json": self.meta_catalog / "catalog.json",
                f"{mod.GITHUB_RAW_CATALOG}/catalog.json.sig": self.meta_catalog / "catalog.json.sig",
                f"{mod.GITHUB_RAW_STABLE}/{mod.MANIFEST_NAME}": self.manifest,
                f"{mod.GITHUB_RAW_STABLE}/{mod.MANIFEST_SIG_NAME}": self.manifest_sig,
                mod.github_release_asset_url(tag, mod.ARCHIVE_NAME): self.archive,
                mod.github_release_asset_url(tag, mod.SIGNATURE_NAME): self.archive_sig,
            }
            # Fail all CNB URLs so downloader must fall back to GitHub.
            opener = self._make_opener(files, fail_prefix=mod.CNB_REPOSITORY_URL)

            secret_inputs = iter([
                "too-short",
                "first-valid-pw-123",
                "mismatched-pw-123",
                "owner-final-password-123",
                "owner-final-password-123",
            ])
            tty_output = io.StringIO()

            def read_secret(prompt):
                tty_output.write(prompt)
                return next(secret_inputs)

            fake_tty = stage2_mod.InteractiveTerminal(
                read_line=lambda: "",
                read_secret=read_secret,
                write=tty_output.write,
                close=lambda: None,
            )

            stdout_buf = io.StringIO()
            args = mod.build_parser().parse_args(["--root", str(root)])
            with patch.object(mod, "OFFICIAL_PUBLIC_KEY_PEM", self.pub_pem), \
                    patch.object(mod, "OFFICIAL_PUBLIC_KEY_SHA256", self.fp), \
                    contextlib.redirect_stdout(stdout_buf), \
                    contextlib.redirect_stderr(io.StringIO()):
                rc = mod.run_installer(
                    args,
                    opener=opener,
                    tty_factory=lambda: fake_tty,
                    deploy_runner=_local_deploy_runner,
                )

            self.assertEqual(rc, 0)
            self.assertEqual(list((root / "data").glob("xmhub-install.*")), [])
            self.assertIn("密码长度不足 12 个字符", tty_output.getvalue())
            self.assertIn("两次输入的管理密码不一致", tty_output.getvalue())

            anchor = root / "data/plugin/plugin-hub/trusted-repository-public.pem"
            self.assertEqual(anchor.read_bytes(), self.pub_key.read_bytes())
            auth = LanAuthManager(root / "data/plugin/plugin-hub/security/lan-auth.json")
            self.assertTrue(auth.authenticate_login("owner-final-password-123")[0])

            out_text = stdout_buf.getvalue()
            self.assertIn("安装完成", out_text)
            self.assertIn("u10001", out_text)
            self.assertIn("18443", out_text)
            self.assertIn("SHA-256 指纹", out_text)

    def test_tampered_manifest_archive_unsafe_tar_and_suppressed_fail_closed(self) -> None:
        mod = self.mod
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            root = work / "nas"
            (root / "data/plugin").mkdir(parents=True)
            (root / "data/plugin/u10001.list").write_text("{}", encoding="utf-8")
            tag = f"v{HUB_VERSION}"

            # 1. --public-key-sha256 mismatch
            bad_fp_args = mod.build_parser().parse_args(["--root", str(root), "--public-key-sha256", "0" * 64])
            with patch.object(mod, "OFFICIAL_PUBLIC_KEY_PEM", self.pub_pem), \
                    patch.object(mod, "OFFICIAL_PUBLIC_KEY_SHA256", self.fp):
                with self.assertRaises(mod.InstallerError) as exc:
                    mod.run_installer(bad_fp_args, opener=lambda *a, **k: None, tty_factory=lambda: None)
                self.assertEqual(exc.exception.code, "PUBLIC_KEY_FINGERPRINT_MISMATCH")

            # 2. Tampered hub-release.json.sig
            bad_sig = work / "bad-manifest.sig"
            bad_sig.write_bytes(b"corrupted-sig")
            files = {
                f"{mod.CNB_RAW_STABLE}/{mod.MANIFEST_NAME}": self.manifest,
                f"{mod.CNB_RAW_STABLE}/{mod.MANIFEST_SIG_NAME}": bad_sig,
            }
            args = mod.build_parser().parse_args(["--root", str(root), "--channel", "cnb"])
            with patch.object(mod, "OFFICIAL_PUBLIC_KEY_PEM", self.pub_pem), \
                    patch.object(mod, "OFFICIAL_PUBLIC_KEY_SHA256", self.fp):
                with self.assertRaises(mod.InstallerError) as exc:
                    mod.run_installer(args, opener=self._make_opener(files), tty_factory=lambda: None)
                self.assertEqual(exc.exception.code, "SIGNATURE_VERIFICATION_FAILED")

            # 3. suppressUpdate: true stops default install
            sup_manifest = work / "sup-manifest.json"
            sup_manifest_sig = work / "sup-manifest.json.sig"
            sup_manifest.write_bytes(build_stable_release(HUB_VERSION, self.archive, suppress_update=True))
            sign_detached(sup_manifest, self.signing_key, sup_manifest_sig)
            sup_files = {
                f"{mod.CNB_RAW_STABLE}/{mod.MANIFEST_NAME}": sup_manifest,
                f"{mod.CNB_RAW_STABLE}/{mod.MANIFEST_SIG_NAME}": sup_manifest_sig,
            }
            with patch.object(mod, "OFFICIAL_PUBLIC_KEY_PEM", self.pub_pem), \
                    patch.object(mod, "OFFICIAL_PUBLIC_KEY_SHA256", self.fp):
                with self.assertRaises(mod.InstallerError) as exc:
                    mod.run_installer(args, opener=self._make_opener(sup_files), tty_factory=lambda: None)
                self.assertEqual(exc.exception.code, "RELEASE_SUPPRESSED")

            # 4. Tampered archive payload fails before extract and cleans temp dir
            tampered_archive = work / "tampered.tar.gz"
            raw_bytes = bytearray(self.archive.read_bytes())
            raw_bytes[-5] ^= 0xFF
            tampered_archive.write_bytes(bytes(raw_bytes))
            tampered_files = {
                f"{mod.CNB_RAW_STABLE}/{mod.MANIFEST_NAME}": self.manifest,
                f"{mod.CNB_RAW_STABLE}/{mod.MANIFEST_SIG_NAME}": self.manifest_sig,
                mod.cnb_release_asset_url(tag, mod.ARCHIVE_NAME): tampered_archive,
                mod.cnb_release_asset_url(tag, mod.SIGNATURE_NAME): self.archive_sig,
            }
            with patch.object(mod, "OFFICIAL_PUBLIC_KEY_PEM", self.pub_pem), \
                    patch.object(mod, "OFFICIAL_PUBLIC_KEY_SHA256", self.fp):
                with self.assertRaises(mod.InstallerError) as exc:
                    mod.run_installer(args, opener=self._make_opener(tampered_files), tty_factory=lambda: None)
                self.assertEqual(exc.exception.code, "ARCHIVE_MISMATCH")
            self.assertEqual(list((root / "data").glob("xmhub-install.*")), [])
            self.assertFalse((root / "data/plugin/plugin-hub").exists())

            # 5. Archive containing a symlink is rejected by safe_extract_bootstrap
            evil_tar = work / "evil.tar.gz"
            with tarfile.open(evil_tar, "w:gz") as tf:
                link = tarfile.TarInfo("scripts/deploy.sh")
                link.type = tarfile.SYMTYPE
                link.linkname = "/etc/passwd"
                tf.addfile(link)
            with self.assertRaises(mod.InstallerError) as exc:
                mod.safe_extract_bootstrap(evil_tar, work / "extract-evil")
            self.assertEqual(exc.exception.code, "UNSAFE_ARCHIVE_ENTRY")

    def test_rerun_upgrade_repair_downgrade_and_non_official_anchor(self) -> None:
        mod = self.mod
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            root = work / "nas"
            (root / "data/plugin").mkdir(parents=True)
            (root / "data/plugin/u10001.list").write_text("{}", encoding="utf-8")

            tag = f"v{HUB_VERSION}"
            files = {
                f"{mod.CNB_RAW_STABLE}/{mod.MANIFEST_NAME}": self.manifest,
                f"{mod.CNB_RAW_STABLE}/{mod.MANIFEST_SIG_NAME}": self.manifest_sig,
                mod.cnb_release_asset_url(tag, mod.ARCHIVE_NAME): self.archive,
                mod.cnb_release_asset_url(tag, mod.SIGNATURE_NAME): self.archive_sig,
            }
            opener = self._make_opener(files)

            # Seed an older Hub 1.0.0 installation with a plugin and LAN password.
            old_deploy = mod.build_parser().parse_args(["--root", str(root), "--channel", "cnb", "--lan-password-stdin"])
            # Install current first, then downgrade version marker to 1.0.0 to simulate older installed Hub.
            with patch.object(mod, "OFFICIAL_PUBLIC_KEY_PEM", self.pub_pem), \
                    patch.object(mod, "OFFICIAL_PUBLIC_KEY_SHA256", self.fp), \
                    patch.object(sys, "stdin", io.StringIO("existing-owner-password-123\n")), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(
                    mod.run_installer(old_deploy, opener=opener, tty_factory=lambda: None, deploy_runner=_local_deploy_runner),
                    0,
                )
            ver_file = root / "data/plugin/plugin-hub/current/hub/VERSION"
            ver_file.write_text("1.0.0\n", encoding="ascii")
            inst = HubInstaller(self.catalog_dir, root / "data/plugin/plugin-hub/trusted-repository-public.pem", "u10001", root=root, execute_system=False)
            inst.install("demoapp")

            # Re-run when installed < target -> auto upgrades and preserves plugin & password.
            up_args = mod.build_parser().parse_args(["--root", str(root), "--channel", "cnb"])
            with patch.object(mod, "OFFICIAL_PUBLIC_KEY_PEM", self.pub_pem), \
                    patch.object(mod, "OFFICIAL_PUBLIC_KEY_SHA256", self.fp), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(
                    mod.run_installer(up_args, opener=opener, tty_factory=lambda: None, deploy_runner=_local_deploy_runner),
                    0,
                )
            self.assertEqual(ver_file.read_text(encoding="ascii").strip(), HUB_VERSION)
            self.assertEqual(inst.installed(), {"demoapp": "1.0.0"})
            self.assertTrue(LanAuthManager(root / "data/plugin/plugin-hub/security/lan-auth.json").authenticate_login("existing-owner-password-123")[0])

            # Same version without --repair in non-interactive mode exits 0 without touching network archive.
            with patch.object(mod, "OFFICIAL_PUBLIC_KEY_PEM", self.pub_pem), \
                    patch.object(mod, "OFFICIAL_PUBLIC_KEY_SHA256", self.fp), \
                    contextlib.redirect_stdout(io.StringIO()) as out_same:
                self.assertEqual(
                    mod.run_installer(
                        up_args,
                        opener=self._make_opener({
                            f"{mod.CNB_RAW_STABLE}/{mod.MANIFEST_NAME}": self.manifest,
                            f"{mod.CNB_RAW_STABLE}/{mod.MANIFEST_SIG_NAME}": self.manifest_sig,
                        }),
                        tty_factory=lambda: None,
                        deploy_runner=lambda *a, **k: self.fail("should not invoke deploy when skipping repair"),
                    ),
                    0,
                )
            self.assertIn("无需重复安装", out_same.getvalue())

            # Same version with --repair invokes local repair directly without downloading archive.
            rep_args = mod.build_parser().parse_args(["--root", str(root), "--channel", "cnb", "--repair"])
            calls: list[list[str]] = []

            def spy_deploy(deploy_sh: Path, d_args, *, password_stdin=None):
                calls.append(list(d_args))
                return _local_deploy_runner(deploy_sh, d_args, password_stdin=password_stdin)

            with patch.object(mod, "OFFICIAL_PUBLIC_KEY_PEM", self.pub_pem), \
                    patch.object(mod, "OFFICIAL_PUBLIC_KEY_SHA256", self.fp), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(
                    mod.run_installer(
                        rep_args,
                        opener=self._make_opener({
                            f"{mod.CNB_RAW_STABLE}/{mod.MANIFEST_NAME}": self.manifest,
                            f"{mod.CNB_RAW_STABLE}/{mod.MANIFEST_SIG_NAME}": self.manifest_sig,
                        }),
                        tty_factory=lambda: None,
                        deploy_runner=spy_deploy,
                    ),
                    0,
                )
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][0], "repair")

            # Installed version higher than target refuses downgrade.
            ver_file.write_text("99.0.0\n", encoding="ascii")
            with patch.object(mod, "OFFICIAL_PUBLIC_KEY_PEM", self.pub_pem), \
                    patch.object(mod, "OFFICIAL_PUBLIC_KEY_SHA256", self.fp):
                with self.assertRaises(mod.InstallerError) as exc:
                    mod.run_installer(up_args, opener=opener, tty_factory=lambda: None)
                self.assertEqual(exc.exception.code, "DOWNGRADE_NOT_SUPPORTED")

            # Non-official trust anchor fails closed before doing anything.
            other_priv, other_pub = work / "other.key", work / "other.pub"
            ensure_signing_key(other_priv, other_pub, create=True)
            (root / "data/plugin/plugin-hub/trusted-repository-public.pem").write_bytes(other_pub.read_bytes())
            with patch.object(mod, "OFFICIAL_PUBLIC_KEY_PEM", self.pub_pem), \
                    patch.object(mod, "OFFICIAL_PUBLIC_KEY_SHA256", self.fp):
                with self.assertRaises(mod.InstallerError) as exc:
                    mod.run_installer(up_args, opener=opener, tty_factory=lambda: None)
                self.assertEqual(exc.exception.code, "NON_OFFICIAL_TRUST_ANCHOR")

    def test_owner_detection_multi_user_and_override(self) -> None:
        mod = stage2_mod
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plugin_dir = root / "data/plugin"
            plugin_dir.mkdir(parents=True)
            (plugin_dir / "u10001.list").write_text("{}", encoding="utf-8")
            # A native launcher can survive without native-access.json. Its info
            # normally contains a version but no user_id.
            hub_dir = plugin_dir / "plugin-hub"
            hub_dir.mkdir()
            for entry in ('{"info":{"version":"1.0.0"}}', '{"info":null}', '{'):
                with self.subTest(entry=entry):
                    (hub_dir / "native-entry.json").write_text(entry, encoding="utf-8")
                    self.assertEqual(mod.resolve_owner_id(root, None, None), "u10001")
                    self.assertEqual(detect_owner_user_ids(root), (None, ["u10001"]))
            (plugin_dir / "u10002.list").write_text("{}", encoding="utf-8")

            with self.assertRaises(mod.InstallerError) as exc:
                mod.resolve_owner_id(root, None, None)
            self.assertEqual(exc.exception.code, "AMBIGUOUS_USER_ID")

            buf = io.StringIO()
            # Bad bytes must not select a default owner, cancel the prompt or confirm repair.
            answers = io.BytesIO(b"\xff\n2\n\xff\nu10001\ny\xff\n")
            tty = mod._wrap_tty_stream(0, answers, buf)
            self.assertEqual(mod.resolve_owner_id(root, None, tty), "u10002")
            self.assertIn("输入无效", buf.getvalue())
            self.assertIn("[1] u10001", buf.getvalue())
            self.assertIn("[2] u10002", buf.getvalue())
            self.assertEqual(mod.resolve_owner_id(root / "empty", None, tty), "u10001")
            self.assertFalse(mod._confirm_repair(tty, HUB_VERSION))

            access = hub_dir / "native-access.json"
            access.write_text('{"user_id": "u10005"}', encoding="utf-8")
            self.assertEqual(mod.resolve_owner_id(root, None, None), "u10005")
            self.assertEqual(mod.resolve_owner_id(root, "10099", None), "u10099")

    def test_initial_password_requires_echo_control_or_redirected_input(self) -> None:
        reader = io.BytesIO(b"unread\n")
        writer = io.StringIO()
        tty = stage2_mod._wrap_tty_stream(0, reader, writer)
        with patch.object(stage2_mod, "termios", None), self.assertRaises(stage2_mod.InstallerError) as error:
            tty.read_secret("password: ")
        self.assertEqual(error.exception.code, "LAN_PASSWORD_REQUIRED")
        self.assertEqual(reader.tell(), 0)
        self.assertEqual(writer.getvalue(), "")

        # A piped shell script leaves no password on the saved stdin descriptor.
        with tempfile.TemporaryFile() as source, patch.object(stage2_mod, "_ORIG_STDIN_FD", source.fileno()):
            with self.assertRaises(stage2_mod.InstallerError) as error:
                stage2_mod.read_password_from_stdin()
            self.assertEqual(error.exception.code, "LAN_PASSWORD_REQUIRED")
            self.assertIn("curl | sh", str(error.exception))
            source.write("测试首次部署的非 ASCII 密码\n".encode("utf-8"))
            source.seek(0)
            self.assertEqual(stage2_mod.read_password_from_stdin(), "测试首次部署的非 ASCII 密码")

    @unittest.skipUnless(os.name == "posix", "POSIX SSH shell")
    def test_invalid_password_encoding_stops_both_installers_before_saving(self) -> None:
        mod = self.mod
        tag = f"v{HUB_VERSION}"
        opener = self._make_opener({
            f"{mod.CNB_RAW_STABLE}/{mod.MANIFEST_NAME}": self.manifest,
            f"{mod.CNB_RAW_STABLE}/{mod.MANIFEST_SIG_NAME}": self.manifest_sig,
            mod.cnb_release_asset_url(tag, mod.ARCHIVE_NAME): self.archive,
            mod.cnb_release_asset_url(tag, mod.SIGNATURE_NAME): self.archive_sig,
        })
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "nas"
            (root / "data/plugin").mkdir(parents=True)
            (root / "data/plugin/u10001.list").write_text("{}", encoding="utf-8")
            auth_file = root / "data/plugin/plugin-hub/security/lan-auth.json"
            args = mod.build_parser().parse_args(["--root", str(root), "--channel", "cnb", "--lan-password-stdin"])
            # The longer input used to pass the length check after lossy decoding.
            for count in (6, 12):
                data = b"\xb2\xe2" * count + b"\n"
                with self.subTest(count=count), tempfile.TemporaryFile() as source:
                    source.write(data)
                    source.seek(0)
                    with (patch.object(mod, "OFFICIAL_PUBLIC_KEY_PEM", self.pub_pem),
                          patch.object(mod, "OFFICIAL_PUBLIC_KEY_SHA256", self.fp),
                          patch.dict(os.environ, {"XMHUB_INSTALLER_STDIN_FD": str(source.fileno())}),
                          contextlib.redirect_stdout(io.StringIO()),
                          self.assertRaisesRegex(mod.InstallerError, "UTF-8") as failure):
                        mod.run_installer(args, opener=opener, tty_factory=lambda: None)
                    self.assertEqual(failure.exception.code, "LAN_PASSWORD_REQUIRED")
                    self.assertFalse(auth_file.exists())

                    proc = subprocess.run(
                        ["/bin/sh", str(REPO_ROOT / "scripts/deploy.sh"), "install", "--root", str(root),
                         "--catalog", str(self.catalog_dir), "--trust-catalog-key", "--lan-password-stdin", "--json"],
                        input=data, capture_output=True,
                    )
                    self.assertNotEqual(proc.returncode, 0)
                    self.assertNotIn(b"Traceback", proc.stderr)
                    payload = json.loads(proc.stdout)
                    self.assertEqual(payload["errorCode"], "LAN_PASSWORD_REQUIRED")
                    self.assertIn("UTF-8", payload["error"])
                    self.assertFalse(auth_file.exists())

    @unittest.skipUnless(os.name == "posix", "POSIX SSH terminal")
    def test_password_prompt_stops_on_echo_errors_and_restores_after_interrupt(self) -> None:
        mod = stage2_mod
        termios = mod.termios
        reader, writer = io.BytesIO(b"unread\n"), io.StringIO()
        tty = mod._wrap_tty_stream(0, reader, writer)
        original = [0, 0, 0, termios.ECHO]
        with (patch.object(os, "isatty", return_value=True),
              patch.object(mod, "_ORIG_STDIN_FD", 0),
              patch.object(termios, "tcgetattr", return_value=original),
              patch.object(termios, "tcsetattr") as change):
            with self.assertRaisesRegex(mod.InstallerError, "去掉 --lan-password-stdin") as failure:
                mod.read_password_from_stdin()
            self.assertEqual(failure.exception.code, "LAN_PASSWORD_REQUIRED")

            change.side_effect = termios.error("cannot disable")
            with self.assertRaisesRegex(mod.InstallerError, "关闭终端回显"):
                mod.prompt_initial_password(tty)
            self.assertEqual(change.call_count, 1)
            self.assertEqual(writer.getvalue(), "")
            self.assertEqual(reader.tell(), 0)

            change.reset_mock(side_effect=True)
            with patch.object(reader, "readline", side_effect=KeyboardInterrupt), self.assertRaises(mod.InstallerError) as failure:
                mod.prompt_initial_password(tty)
            self.assertEqual(failure.exception.code, "PASSWORD_INPUT_CANCELLED")
            flags = termios.TCSAFLUSH | getattr(termios, "TCSASOFT", 0)
            self.assertEqual([c.args for c in change.call_args_list], [(0, flags, [0, 0, 0, 0]), (0, flags, original)])

            change.side_effect = [None, termios.error("cannot restore")]
            with self.assertRaisesRegex(mod.InstallerError, "reset"):
                tty.read_secret("password: ")
            self.assertTrue(writer.getvalue().endswith("password: \n"))

            change.side_effect = [None, termios.error("cannot restore")]
            with (patch.object(writer, "flush", side_effect=[None, BrokenPipeError()]),
                  self.assertRaisesRegex(mod.InstallerError, "reset")):
                tty.read_secret("password: ")

    @unittest.skipUnless(hasattr(os, "openpty"), "POSIX SSH terminal")
    def test_tty_invalid_password_bytes_and_sigterm_at_echo_change(self) -> None:
        mod = stage2_mod
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        os.set_blocking(slave, False)
        with patch.object(mod, "_ORIG_STDIN_FD", slave), contextlib.redirect_stderr(io.StringIO()) as writer:
            tty = mod.open_interactive_terminal()
        self.addCleanup(tty.close)
        original = mod.termios.tcgetattr(slave)
        set_attrs = mod.termios.tcsetattr

        def interrupt_after_change(fd, flags, attrs):
            set_attrs(fd, flags, attrs)
            if not attrs[3] & mod.termios.ECHO:
                signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)

        # The terminal has changed, but tcsetattr has not returned to the caller yet.
        previous = signal.signal(signal.SIGTERM, signal.SIG_DFL)
        self.addCleanup(signal.signal, signal.SIGTERM, previous)
        with (patch.object(mod.termios, "tcsetattr", side_effect=interrupt_after_change),
              patch.object(writer, "write", side_effect=BrokenPipeError()),
              self.assertRaises(SystemExit) as exit_signal):
            tty.read_secret("password: ")
        self.assertEqual(exit_signal.exception.code, 143)
        self.assertEqual(mod.termios.tcgetattr(slave), original)
        self.assertEqual(signal.getsignal(signal.SIGTERM), signal.SIG_DFL)

        def custom_handler(signum, frame):
            self.fail("unexpected SIGTERM")

        def enter_invalid_bytes(prompt):
            if prompt.strip():
                self.assertIs(signal.getsignal(signal.SIGTERM), custom_handler)
                self.assertFalse(mod.termios.tcgetattr(slave)[3] & mod.termios.ECHO)
                os.write(master, b"\xb2\xe2" * 12 + b"\n")
                self.assertTrue(select.select([slave], [], [], 2)[0])

        signal.signal(signal.SIGTERM, custom_handler)
        with (patch.object(writer, "write", side_effect=enter_invalid_bytes),
              self.assertRaisesRegex(mod.InstallerError, "UTF-8") as failure):
            tty.read_secret("password: ")
        self.assertEqual(failure.exception.code, "LAN_PASSWORD_REQUIRED")
        self.assertEqual(mod.termios.tcgetattr(slave), original)
        self.assertIs(signal.getsignal(signal.SIGTERM), custom_handler)

    @unittest.skipUnless(os.name == "posix", "POSIX SSH shell")
    def test_shell_entrypoints_ignore_ssh_python_settings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            root = work / "测试 NAS"
            (root / "data/plugin").mkdir(parents=True)
            (root / "data/plugin/u10001.list").write_text("{}", encoding="utf-8")
            (work / "json.py").write_text("raise RuntimeError('wrong json module')", encoding="ascii")
            env = dict(os.environ, PYTHONHOME=str(work), PYTHONPATH=str(work),
                       PYTHONUTF8="0", PYTHONIOENCODING="ascii", LC_ALL="C")
            help_result = subprocess.run(
                ["/bin/sh", "-s", "--", "--help"], cwd=work, env=env,
                input=(REPO_ROOT / "install.sh").read_bytes(), capture_output=True,
            )
            self.assertEqual(help_result.returncode, 0, help_result.stderr)
            self.assertIn("社区插件市场", help_result.stdout.decode("utf-8"))

            password = "测试首次部署的非 ASCII 密码"
            install = subprocess.run(
                ["/bin/sh", str(REPO_ROOT / "scripts/deploy.sh"), "install", "--root", str(root),
                 "--catalog", str(self.catalog_dir), "--trust-catalog-key", "--lan-password-stdin"],
                cwd=work, env=env, input=password + "\n", capture_output=True, encoding="utf-8",
            )
            self.assertEqual(install.returncode, 0, install.stderr)
            self.assertIn("已自动识别机主账号", install.stdout)
            auth = LanAuthManager(root / "data/plugin/plugin-hub/security/lan-auth.json")
            self.assertTrue(auth.authenticate_login(password)[0])

    def test_shell_preamble_and_deploy_env_supplement_sbin_path(self) -> None:
        mod = stage2_mod
        install_sh = (REPO_ROOT / "install.sh").read_text(encoding="utf-8")
        deploy_sh = (REPO_ROOT / "scripts/deploy.sh").read_text(encoding="utf-8")
        for script_text in (install_sh, deploy_sh):
            self.assertIn("for _p in /usr/local/sbin /usr/local/bin /usr/sbin /usr/bin /sbin /bin; do", script_text)
            self.assertIn("export PATH", script_text)

        self.assertEqual(
            mod._augmented_posix_path("/usr/local/bin:/usr/bin:/bin"),
            "/usr/local/bin:/usr/bin:/bin:/usr/local/sbin:/usr/sbin:/sbin",
        )
        self.assertEqual(
            mod._augmented_posix_path("/usr/sbin:/usr/local/bin:/usr/bin:/bin"),
            "/usr/sbin:/usr/local/bin:/usr/bin:/bin:/usr/local/sbin:/sbin",
        )

        captured: dict[str, object] = {}

        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["env"] = kwargs.get("env")
            return subprocess.CompletedProcess(cmd, 0, stdout='{"ok": true}\n', stderr="")

        with patch.object(mod.os, "name", "posix"), \
                patch.dict(mod.os.environ, {"PATH": "/usr/local/bin:/usr/bin:/bin", "PYTHONHOME": "/missing",
                                            "PYTHONPATH": ".", "PYTHONIOENCODING": "ascii", "PYTHONUTF8": "0"}), \
                patch.object(mod, "find_sh", return_value="/bin/sh"), \
                patch.object(mod.subprocess, "run", side_effect=fake_run):
            result = mod._invoke_deploy_script(Path("/data/plugin/plugin-hub/current/scripts/deploy.sh"), ["repair"])

        self.assertTrue(result["ok"])
        env = captured["env"]
        assert isinstance(env, dict)
        self.assertNotIn("PYTHONHOME", env)
        self.assertNotIn("PYTHONPATH", env)
        self.assertNotIn("PYTHONIOENCODING", env)
        self.assertEqual(env["PYTHONUTF8"], "1")
        path_parts = env["PATH"].split(":")
        self.assertIn("/usr/sbin", path_parts)
        self.assertIn("/sbin", path_parts)
        self.assertIn("/usr/local/sbin", path_parts)


if __name__ == "__main__":
    unittest.main()

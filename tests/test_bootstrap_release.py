"""Exercise the release archive as a first-time operator with an independent public key."""

import json
import os
import secrets
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

from hub.manifest import verify_signed_catalog_dir
from hub.signing import ensure_signing_key, find_openssl
from hub.version import HUB_VERSION, parse_version
from scripts.build_bootstrap import build_bootstrap
from scripts.build_catalog import build_catalog, build_plugin_release
from tests._helpers import REPO_ROOT, build_sample_catalog


class BootstrapReleaseTest(unittest.TestCase):
    def test_signed_archive_installs_only_its_issuers_catalog(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            key = work / "keys" / "test-signing.pem"
            catalog = work / "issuer/catalog"
            info = build_catalog(catalog, key, create_key=True, plugin_ids=["devicemanager"])
            pin = info["fingerprint"]
            independent_public_key = work / "issuer.pem"
            independent_public_key.write_bytes((catalog / "repository-public.pem").read_bytes())
            other_catalog, _, _ = build_sample_catalog(work / "other")
            published = work / "public-index"
            published.mkdir()
            for name in ("catalog.json", "catalog.json.sig"):
                shutil.copyfile(catalog / name, published / name)
            shutil.copytree(catalog / "icons", published / "icons")
            release = work / "release"
            built = subprocess.run(
                [sys.executable, "scripts/build_bootstrap.py", "--output", str(release),
                 "--catalog-dir", str(published), "--signing-key", str(key)],
                cwd=REPO_ROOT, capture_output=True, text=True,
            )
            self.assertEqual(built.returncode, 0, built.stderr)
            self.assertEqual({p.name for p in release.iterdir()},
                             {"xmhub-bootstrap.tar.gz", "xmhub-bootstrap.tar.gz.sig", "repository-public.pem"})

            archive = release / "xmhub-bootstrap.tar.gz"
            self.assertEqual((release / "repository-public.pem").read_bytes(), independent_public_key.read_bytes())
            verify = [find_openssl(), "dgst", "-sha256", "-verify", str(independent_public_key),
                      "-signature", str(release / "xmhub-bootstrap.tar.gz.sig")]
            verified = subprocess.run([*verify, str(archive)], capture_output=True)
            self.assertEqual(verified.returncode, 0, verified.stderr)
            damaged = work / "damaged.tar.gz"
            damaged.write_bytes(archive.read_bytes() + b"changed")
            self.assertNotEqual(subprocess.run([*verify, str(damaged)], capture_output=True).returncode, 0)

            unpacked = work / "unpacked"
            with tarfile.open(archive, "r:gz") as bundle:
                bundle.extractall(unpacked, filter="data")
            for name in ("catalog.json", "catalog.json.sig", info["catalog"]["packages"][0]["icon"]):
                self.assertEqual((unpacked / "catalog" / name).read_bytes(), (published / name).read_bytes())
            self.assertFalse((unpacked / "catalog/bundles").exists())
            self.assertFalse((unpacked / "hub/services").exists())
            bundled_version = (unpacked / "hub" / "VERSION").read_text(encoding="ascii").strip()
            self.assertEqual(bundled_version, HUB_VERSION)
            parse_version(bundled_version)
            root = work / "nas"
            root.mkdir()
            if os.name == "nt":
                entry = [sys.executable, "-E", "-X", "utf8", "-m", "hub.deploy"]
            else:
                entry = ["sh", "scripts/deploy.sh"]
            install = [*entry, "install", "--root", str(root), "--user-id", "u10001",
                       "--json", "--lan-password-stdin", "--catalog"]
            rejected = subprocess.run(
                [*install, str(other_catalog)], cwd=unpacked, input="", capture_output=True, encoding="utf-8",
            )
            self.assertNotEqual(rejected.returncode, 0)
            self.assertEqual(json.loads(rejected.stdout)["errorCode"], "TRUST_ANCHOR_FINGERPRINT_MISMATCH")
            anchor = root / "data/plugin/plugin-hub/trusted-repository-public.pem"
            self.assertFalse(anchor.exists())
            accepted = subprocess.run(
                [*install, str(unpacked / "catalog")], cwd=unpacked, input=secrets.token_urlsafe(24) + "\n",
                capture_output=True, encoding="utf-8",
            )
            self.assertEqual(accepted.returncode, 0, accepted.stderr or accepted.stdout)
            self.assertEqual(json.loads(accepted.stdout)["trustAnchor"]["sha256"], pin)
            self.assertEqual(anchor.read_bytes(), independent_public_key.read_bytes())
            installed_version = anchor.parent / "current" / "hub" / "VERSION"
            self.assertEqual(installed_version.read_text(encoding="ascii").strip(), bundled_version)

    def test_first_hub_can_start_with_a_signed_empty_catalog(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            issuer = work / "issuer.pem"
            key = work / "signing.pem"
            ensure_signing_key(key, issuer, create=True)
            build_bootstrap("HEAD", key, None, work / "release")
            with tarfile.open(work / "release/xmhub-bootstrap.tar.gz", "r:gz") as archive:
                archive.extractall(work / "unpacked", filter="data")
            initial = verify_signed_catalog_dir(work / "unpacked/catalog", issuer)
            self.assertEqual(initial["packages"], [])
            root = work / "empty-nas"
            root.mkdir()
            installed = subprocess.run(
                [sys.executable, "-E", "-X", "utf8", "-m", "hub.deploy", "install", "--root", str(root),
                 "--user-id", "u10001", "--catalog", "catalog", "--lan-password-stdin", "--json"],
                cwd=work / "unpacked", input=secrets.token_urlsafe(24) + "\n", capture_output=True, encoding="utf-8",
            )
            self.assertEqual(installed.returncode, 0, installed.stderr or installed.stdout)
            self.assertEqual(json.loads(installed.stdout)["catalog"]["packageCount"], 0)

    def test_plugin_release_builds_only_the_exact_tagged_adapter(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            key = work / "signing.pem"
            ensure_signing_key(key, work / "issuer.pem", create=True)
            version = json.loads((REPO_ROOT / "adapters/devicemanager/spec.json").read_text(encoding="utf-8"))["version"]
            output = work / "release"
            with self.assertRaisesRegex(ValueError, "Expected release tag"):
                build_plugin_release("devicemanager", "v" + HUB_VERSION, key, output)
            self.assertFalse(output.exists())
            tag = f"plugin-devicemanager-v{version}"
            entry = build_plugin_release("devicemanager", tag, key, output)
            self.assertEqual(entry["releaseTag"], tag)
            self.assertEqual({item.name for item in output.iterdir()},
                             {f"devicemanager-{version}.mihub", "package-entry.json"})
            self.assertEqual(json.loads((output / "package-entry.json").read_text(encoding="utf-8")), entry)

            rolling_out = work / "rolling-release"
            rolling_entry = build_plugin_release("devicemanager", "plugins", key, rolling_out)
            self.assertEqual(rolling_entry["releaseTag"], "plugins")
            self.assertEqual({item.name for item in rolling_out.iterdir()},
                             {f"devicemanager-{version}.mihub", "package-entry.json"})
            self.assertEqual(json.loads((rolling_out / "package-entry.json").read_text(encoding="utf-8")), rolling_entry)

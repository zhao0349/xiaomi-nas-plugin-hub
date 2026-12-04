"""Exercise the release archive as a first-time operator with an independent public key."""

import json
import os
import secrets
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

from hub.signing import find_openssl
from hub.version import HUB_VERSION, parse_version
from scripts.build_catalog import build_catalog
from scripts.prepare_catalog_branch import prepare_catalog_branch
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
            release = work / "release"
            built = subprocess.run(
                [sys.executable, "scripts/build_bootstrap.py", "--output", str(release),
                 "--catalog-dir", str(catalog), "--signing-key", str(key)],
                cwd=REPO_ROOT, capture_output=True, text=True,
            )
            self.assertEqual(built.returncode, 0, built.stderr)
            published = work / "public-index"
            package = info["catalog"]["packages"][0]
            prepare_catalog_branch(release, package["releaseTag"], published)
            for name in ("catalog.json", "catalog.json.sig", package["icon"]):
                self.assertEqual((published / name).read_bytes(), (catalog / name).read_bytes())
            self.assertFalse((published / "bundles").exists())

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

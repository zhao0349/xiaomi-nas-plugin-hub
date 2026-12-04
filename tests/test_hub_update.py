"""Exercise a signed Hub update without touching the host or a public release."""

import io
import json
import os
import shutil
import tarfile
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

from hub import updater
from hub.deploy import deploy_install
from hub.installer import HubInstaller
from hub.signing import sign_detached
from hub.version import HUB_VERSION, parse_version
from scripts.build_bootstrap import BOOTSTRAP_PATHS, build_archive
from tests._helpers import REPO_ROOT, build_sample_catalog


class HubUpdateTest(unittest.TestCase):
    @unittest.skipUnless(os.name == "posix", "The NAS deployment entry point runs in /bin/sh")
    def test_one_click_upgrade_preserves_installed_state_and_requires_pinned_signature(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            root = work / "nas"
            root.mkdir()
            key = work / "keys" / "signing.pem"
            catalog, public_key, fingerprint = build_sample_catalog(work / "repository", signing_key=key)
            user_id = "u10001"
            deploy_install(user_id=user_id, catalog_dir=catalog, trusted_public_key=public_key, root=root,
                           initial_password_reader=lambda: "isolated-update-test-password")
            hub_root = root / "data/plugin/plugin-hub"
            anchor = hub_root / "trusted-repository-public.pem"
            installer = HubInstaller(root=root, user_id=user_id, public_key=anchor, catalog_dir=hub_root / "catalog",
                                     execute_system=False)
            manager = updater.HubUpdater(installer)
            current = hub_root / "current"
            marker = current / "hub/VERSION"
            auth = hub_root / "security/lan-auth.json"
            old_auth = auth.read_bytes()
            old_release = current.resolve()
            self.assertEqual(marker.read_text().strip(), HUB_VERSION)

            # Use the real release packer with the installed runtime as the next version's source.
            major, minor, patch_version = parse_version(HUB_VERSION)
            version = f"{major}.{minor}.{patch_version + 1}"
            candidate = work / "candidate"
            shutil.copytree(current, candidate)
            (candidate / "hub/VERSION").write_text(version + "\n", encoding="ascii")
            source = work / "source.tar"
            with tarfile.open(source, "w") as archive:
                for name in BOOTSTRAP_PATHS:
                    path = candidate / name
                    archive.add(path if path.exists() else REPO_ROOT / name, arcname=name)
            package = work / updater.ARCHIVE_NAME
            signature = work / updater.SIGNATURE_NAME
            build_archive(source, hub_root / "catalog", package, fingerprint)
            sign_detached(package, key, signature)
            valid_signature = signature.read_bytes()
            advertised_version = version

            def open_fixture(url):
                tag = "v" + advertised_version
                prefix = f"{updater.REPOSITORY_URL}/releases/download/{tag}/"
                if url == updater.RELEASE_API:
                    release = {"draft": False, "prerelease": False, "tag_name": tag, "assets": [
                        {"name": p.name, "browser_download_url": prefix + p.name} for p in (package, signature)
                    ]}
                    return io.BytesIO(json.dumps(release).encode())
                return {prefix + package.name: package, prefix + signature.name: signature}[url].open("rb")

            with patch.object(updater, "_open_url", side_effect=open_fixture), \
                    patch.object(manager, "_start_update_service") as start_service, \
                    patch.object(manager, "_update_unit_active", return_value=True):
                self.assertEqual(manager.check()["status"], "available")
                signature.write_bytes(b"damaged signature")
                self.assertEqual(manager.install(version)["status"], "installing")
                self.assertEqual(manager.install(version)["status"], "installing")
                start_service.assert_called_once()
                self.assertFalse(updater.run_update(root, user_id))
                self.assertEqual(manager.status()["status"], "failed")
                self.assertEqual(current.resolve(), old_release)
                self.assertEqual(marker.read_text().strip(), HUB_VERSION)
                self.assertEqual(anchor.read_bytes(), public_key.read_bytes())
                self.assertEqual(auth.read_bytes(), old_auth)

                signature.write_bytes(valid_signature)
                advertised_version = f"{major}.{minor}.{patch_version + 2}"
                self.assertEqual(manager.check()["latestVersion"], advertised_version)
                manager.install(advertised_version)
                self.assertFalse(updater.run_update(root, user_id))
                self.assertEqual(marker.read_text().strip(), HUB_VERSION)
                with self.assertRaises(updater.HubUpdateError):
                    manager.install(advertised_version)

                advertised_version = version
                self.assertEqual(manager.check()["latestVersion"], version)
                manager.install(version)
                self.assertTrue(updater.run_update(root, user_id), manager.status())
                self.assertEqual(manager.status()["status"], "succeeded")
                self.assertEqual(marker.read_text().strip(), version)
                self.assertEqual(anchor.read_bytes(), public_key.read_bytes())
                self.assertEqual(auth.read_bytes(), old_auth)

    def test_no_public_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            installer = HubInstaller(root=root, user_id="u10001", public_key=root / "public.pem", catalog_dir=root / "catalog")
            manager = updater.HubUpdater(installer)
            not_found = urllib.error.HTTPError(updater.RELEASE_API, 404, "Not Found", {}, None)
            with patch.object(updater, "_open_url", side_effect=not_found):
                self.assertEqual(manager.check()["status"], "no_release")
            with self.assertRaises(updater.HubUpdateError):
                manager.install("1.0.0")

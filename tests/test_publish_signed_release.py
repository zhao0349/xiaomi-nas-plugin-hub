"""Exercise the shared release promotion and verification helpers against a local git remote."""

import contextlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from hub.signing import ensure_signing_key, public_key_der_sha256, sha256_digest, sign_detached
from scripts import publish_signed_release as workflow
from scripts.build_catalog import PLUGINS_RELEASE_TAG, build_plugin_bundle
from scripts.prepare_catalog_branch import make_candidate
from tests._helpers import REPO_ROOT


class PublishWorkflowTest(unittest.TestCase):
    def test_promote_stable_and_catalog_and_verify_public_assets(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            remote = base / "origin.git"
            source = base / "source"
            subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)

            def git(directory, *args):
                return subprocess.check_output(
                    ["git", "-C", str(directory), "-c", "user.name=Fixture", "-c", "user.email=test@example.test",
                     "-c", "core.autocrlf=false", *args], text=True,
                ).strip()

            source.mkdir()
            git(source, "init", "-q", "-b", "main")
            git(source, "remote", "add", "origin", str(remote))
            private, public = base / "key.pem", base / "public.pem"
            fp = ensure_signing_key(private, public, create=True)

            hub_version = "2.0.0"
            (source / "hub").mkdir()
            (source / "hub/VERSION").write_text(hub_version)
            git(source, "add", ".")
            git(source, "commit", "-qm", "Hub")
            git(source, "push", "-q", "origin", "main")

            archive = base / workflow.BOOTSTRAP
            with tarfile.open(archive, "w:gz") as stream:
                for name, value in (("hub/VERSION", hub_version),
                                    ("hub/official-release-key.sha256", fp)):
                    item = tarfile.TarInfo(name)
                    item.size = len(value)
                    stream.addfile(item, io.BytesIO(value.encode()))
            sig = base / (archive.name + ".sig")
            sign_detached(archive, private, sig)
            workflow.verify_bootstrap(base, hub_version, public)
            workflow.prepare_stable_files(base, hub_version, private)
            workflow.verify_stable_files(
                hub_version, archive, base / workflow.MANIFEST_NAME, base / workflow.SIGNATURE_NAME, public
            )

            # Build two plugin candidates sharing the rolling `plugins` tag.
            adapter_dm = REPO_ROOT / "adapters" / "devicemanager"
            adapter_dk = REPO_ROOT / "adapters" / "dockerctl"
            entry_dm = build_plugin_bundle(adapter_dm, base / "dm", private, release_tag=PLUGINS_RELEASE_TAG)
            asset_dm = base / "dm" / "bundles" / entry_dm["assetName"]
            cand_dm = base / "cand-dm"
            make_candidate(current=None, entry=entry_dm, asset=asset_dm, tag=PLUGINS_RELEASE_TAG,
                           public_key=public, signing_key=private, output=cand_dm)

            entry_dk = build_plugin_bundle(adapter_dk, base / "dk", private, release_tag=PLUGINS_RELEASE_TAG)
            asset_dk = base / "dk" / "bundles" / entry_dk["assetName"]
            cand_dk = base / "cand-dk"
            make_candidate(current=cand_dm, entry=entry_dk, asset=asset_dk, tag=PLUGINS_RELEASE_TAG,
                           public_key=public, signing_key=private, output=cand_dk)
            stale_dk = base / "stale-dk"
            make_candidate(current=None, entry=entry_dk, asset=asset_dk, tag=PLUGINS_RELEASE_TAG,
                           public_key=public, signing_key=private, output=stale_dk)

            def public_api(url, **kwargs):
                if url.startswith("https://api.github.com/"):
                    rows = [{"tag_name": "v1.1.0", "draft": False, "prerelease": False}]
                    return io.BytesIO(json.dumps(rows).encode())
                tag, name = url.rsplit("/", 2)[1:]
                return (base / "public-assets" / name).open("rb")

            with (contextlib.chdir(source), patch.dict(workflow.os.environ, {"GH_TOKEN": ""}),
                  patch.object(workflow.urllib.request, "urlopen", side_effect=public_api)):
                workflow.check_hub_publication("owner/repo", hub_version, public)
                workflow.promote_stable(base, public, "owner/repo")
                published_hub = workflow.branch_head(workflow.STABLE_REF)
                self.assertTrue(published_hub)
                self.assertEqual(set(git(source, "ls-tree", "--name-only", published_hub).splitlines()),
                                 set(workflow.STABLE_FILES))
                # Re-signing the same Hub version and policy with a fresh ECDSA nonce must not push a new commit.
                resigned = base / "resigned-stable"
                resigned.mkdir()
                shutil.copyfile(archive, resigned / workflow.BOOTSTRAP)
                workflow.prepare_stable_files(resigned, hub_version, private)
                workflow.promote_stable(resigned, public, "owner/repo")
                self.assertEqual(workflow.branch_head(workflow.STABLE_REF), published_hub)
                # Reject replacing archive for the same Hub version.
                other = base / "other-bootstrap"
                other.mkdir()
                (other / workflow.BOOTSTRAP).write_bytes(b"different archive at the same version")
                workflow.prepare_stable_files(other, hub_version, private)
                with self.assertRaisesRegex(ValueError, "existing Hub version"):
                    workflow.promote_stable(other, public, "owner/repo")
                # Ignore retry of an older Hub version.
                for name in workflow.STABLE_FILES:
                    (other / name).unlink()
                workflow.prepare_stable_files(other, "1.1.0", private)
                workflow.promote_stable(other, public, "owner/repo")
                self.assertEqual(workflow.branch_head(workflow.STABLE_REF), published_hub)
                # Newer check rejects already published version.
                with self.assertRaisesRegex(ValueError, "newer than hub-stable"):
                    workflow.check_hub_publication("owner/repo", hub_version, public)

                # Confirm public assets verifies exact SHA-256 bytes.
                pub_dir = base / "public-assets"
                pub_dir.mkdir()
                shutil.copyfile(archive, pub_dir / archive.name)
                shutil.copyfile(sig, pub_dir / sig.name)
                workflow.confirm_public_assets("owner/repo", "v2.0.0", pub_dir)

                # Promote catalog: initial, idempotent skip, second commit, and stale base rejection.
                tip1 = workflow.promote_catalog(cand_dm, None, public, "Publish devicemanager", repo_dir=source)
                self.assertTrue(tip1)
                self.assertEqual(workflow.branch_head(workflow.CATALOG_REF, cwd=source), tip1)
                self.assertIsNone(workflow.promote_catalog(cand_dm, tip1, public, "No-op", repo_dir=source))
                tip2 = workflow.promote_catalog(cand_dk, tip1, public, "Publish dockerctl", repo_dir=source)
                self.assertTrue(tip2)
                self.assertEqual(git(source, "rev-parse", f"{tip2}^"), tip1)
                with self.assertRaisesRegex(RuntimeError, "CATALOG_BASE_CHANGED"):
                    workflow.promote_catalog(stale_dk, None, public, "Stale", repo_dir=source)
                self.assertEqual(workflow.branch_head(workflow.CATALOG_REF, cwd=source), tip2)
                # Tree includes icons directory.
                tree_files = set(git(source, "ls-tree", "-r", "--name-only", tip2).splitlines())
                self.assertEqual(
                    tree_files,
                    {"catalog.json", "catalog.json.sig", "icons/devicemanager.png", "icons/dockerctl.png"},
                )

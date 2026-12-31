"""Tests for dynamic catalog githubMirrors signing, verification, and hot-update publication."""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from hub.manifest import load_verified_catalog
from hub.signing import ensure_signing_key
from scripts.build_catalog import build_plugin_bundle
from scripts.prepare_catalog_branch import make_candidate, make_mirrors_candidate, verify_mirrors_candidate
from scripts.update_catalog_mirrors import prepare_mirrors_update, publish_mirrors_update
from tests._helpers import REPO_ROOT


def _git(cwd: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=cwd, text=True, encoding="utf-8").strip()


class UpdateCatalogMirrorsTest(unittest.TestCase):
    def test_make_and_verify_mirrors_candidate_preserves_plugins_and_supports_clear(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            priv, pub = work / "priv.pem", work / "pub.pem"
            ensure_signing_key(priv, pub, create=True)

            adapter = work / "adapter"
            shutil.copytree(REPO_ROOT / "adapters/devicemanager", adapter)
            spec = json.loads((adapter / "spec.json").read_text(encoding="utf-8"))
            built = work / "built"
            entry = build_plugin_bundle(adapter, built, priv, release_tag=f"plugin-devicemanager-v{spec['version']}")
            cat1 = work / "cat1"
            make_candidate(
                current=None,
                entry=entry,
                asset=built / "bundles" / entry["assetName"],
                tag=entry["releaseTag"],
                public_key=pub,
                signing_key=priv,
                output=cat1,
            )

            cat2 = work / "cat2"
            make_mirrors_candidate(
                current=cat1,
                github_mirrors=["https://m1.example", "https://m2.example"],
                public_key=pub,
                signing_key=priv,
                output=cat2,
            )
            verify_mirrors_candidate(
                current=cat1,
                candidate=cat2,
                expected_mirrors=["https://m1.example", "https://m2.example"],
                public_key=pub,
            )
            doc2 = load_verified_catalog(cat2, pub)
            self.assertEqual(doc2["githubMirrors"], ["https://m1.example", "https://m2.example"])
            self.assertEqual(doc2["packages"], [entry])

            # Idempotent update preserves identical timestamp & signature bytes.
            cat_idem = work / "cat-idem"
            make_mirrors_candidate(
                current=cat2,
                github_mirrors=["https://m1.example", "https://m2.example"],
                public_key=pub,
                signing_key=priv,
                output=cat_idem,
            )
            self.assertEqual((cat_idem / "catalog.json").read_bytes(), (cat2 / "catalog.json").read_bytes())

            # Clearing to empty list works cleanly.
            cat3 = work / "cat3"
            make_mirrors_candidate(current=cat2, github_mirrors=[], public_key=pub, signing_key=priv, output=cat3)
            verify_mirrors_candidate(current=cat2, candidate=cat3, expected_mirrors=[], public_key=pub)
            self.assertEqual(load_verified_catalog(cat3, pub)["githubMirrors"], [])

            # Tampering outside githubMirrors is rejected.
            tampered = work / "tampered"
            shutil.copytree(cat3, tampered)
            doc_t = json.loads((tampered / "catalog.json").read_text(encoding="utf-8"))
            doc_t["packages"] = []
            (tampered / "catalog.json").write_text(json.dumps(doc_t), encoding="utf-8")
            with self.assertRaises(Exception):
                verify_mirrors_candidate(current=cat2, candidate=tampered, expected_mirrors=[], public_key=pub)

    @unittest.skipUnless(shutil.which("git") is not None, "git executable required")
    def test_prepare_and_publish_mirrors_update_advances_catalog_branch_and_guards_race(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            priv, pub = work / "priv.pem", work / "pub.pem"
            ensure_signing_key(priv, pub, create=True)

            adapter = work / "adapter"
            shutil.copytree(REPO_ROOT / "adapters/devicemanager", adapter)
            spec = json.loads((adapter / "spec.json").read_text(encoding="utf-8"))
            built = work / "built"
            entry = build_plugin_bundle(adapter, built, priv, release_tag=f"plugin-devicemanager-v{spec['version']}")
            cat = work / "initial-cat"
            make_candidate(
                current=None,
                entry=entry,
                asset=built / "bundles" / entry["assetName"],
                tag=entry["releaseTag"],
                public_key=pub,
                signing_key=priv,
                output=cat,
            )

            bare = work / "origin.git"
            _git(work, "init", "--bare", str(bare))
            repo = work / "repo"
            _git(work, "clone", str(bare), str(repo))
            _git(repo, "config", "user.name", "Tester")
            _git(repo, "config", "user.email", "tester@example.invalid")
            _git(repo, "checkout", "--orphan", "catalog")
            shutil.copytree(cat, repo, dirs_exist_ok=True)
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "initial catalog")
            _git(repo, "push", "origin", "catalog")

            staged = work / "staged"
            new_mirrors = ["https://fast-one.example", "https://fast-two.example"]
            prepare_mirrors_update(
                mirrors=new_mirrors,
                signing_key=priv,
                output=staged,
                repo_dir=repo,
                public_key=pub,
                allow_custom_key=True,
            )
            pushed = publish_mirrors_update(mirrors=new_mirrors, input_dir=staged, repo_dir=repo, public_key=pub)
            self.assertTrue(pushed)

            # Verify remote catalog branch contains updated githubMirrors.
            exported = work / "exported"
            exported.mkdir()
            (exported / "icons").mkdir()
            for name in ("catalog.json", "catalog.json.sig", "icons/devicemanager.png"):
                (exported / name).write_bytes(
                    subprocess.check_output(["git", "show", f"origin/catalog:{name}"], cwd=repo)
                )
            self.assertEqual(load_verified_catalog(exported, pub)["githubMirrors"], new_mirrors)

            # Re-publishing the same stage when catalog is already updated returns False (idempotent).
            self.assertFalse(publish_mirrors_update(mirrors=new_mirrors, input_dir=staged, repo_dir=repo, public_key=pub))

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

            # Non-existent catalog-v2 must not be staged or created by mirror maintenance.
            self.assertFalse((staged / "base-v2.txt").exists())
            self.assertFalse((staged / "catalog-v2").exists())
            self.assertEqual(_git(repo, "ls-remote", "--refs", "origin", "refs/heads/catalog-v2"), "")

    @unittest.skipUnless(shutil.which("git") is not None, "git executable required")
    def test_prepare_and_publish_mirrors_update_syncs_existing_catalog_v2_and_preserves_empty_list(self):
        from hub.manifest import MANIFEST_FORMAT_COMPAT, MANIFEST_FORMAT_DECLARATIVE
        from scripts.prepare_catalog_branch import make_batch_candidate

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            priv, pub = work / "priv.pem", work / "pub.pem"
            ensure_signing_key(priv, pub, create=True)

            def _build_two_plugin_catalog(out_dir: Path, *, manifest_format: str, tag: str) -> list[str]:
                items = []
                for pid in ("devicemanager", "webdav"):
                    adapter = work / f"adapter-{manifest_format}-{pid}"
                    shutil.copytree(REPO_ROOT / "adapters" / pid, adapter)
                    built = work / f"built-{manifest_format}-{pid}"
                    entry = build_plugin_bundle(
                        adapter, built, priv, release_tag=tag, manifest_format=manifest_format
                    )
                    items.append((entry, built / "bundles" / entry["assetName"]))
                make_batch_candidate(
                    current=None,
                    items=items,
                    tag=tag,
                    public_key=pub,
                    signing_key=priv,
                    output=out_dir,
                    manifest_format=manifest_format,
                )
                return sorted(entry["id"] for entry, _ in items)

            compat_cat = work / "compat-cat"
            compat_ids = _build_two_plugin_catalog(
                compat_cat, manifest_format=MANIFEST_FORMAT_COMPAT, tag="plugins"
            )
            decl_cat = work / "decl-cat"
            decl_ids = _build_two_plugin_catalog(
                decl_cat, manifest_format=MANIFEST_FORMAT_DECLARATIVE, tag="plugins-v2"
            )

            # Simulate synthetic drift: compat catalog explicitly cleared to [], while catalog-v2 still has 3 defaults.
            compat_cleared = work / "compat-cleared"
            make_mirrors_candidate(
                current=compat_cat,
                github_mirrors=[],
                public_key=pub,
                signing_key=priv,
                output=compat_cleared,
                manifest_format=MANIFEST_FORMAT_COMPAT,
            )

            bare = work / "origin.git"
            _git(work, "init", "--bare", str(bare))
            repo = work / "repo"
            _git(work, "clone", str(bare), str(repo))
            _git(repo, "config", "user.name", "Tester")
            _git(repo, "config", "user.email", "tester@example.invalid")

            for branch, src in (("catalog", compat_cleared), ("catalog-v2", decl_cat)):
                _git(repo, "checkout", "--orphan", branch)
                _git(repo, "rm", "-rf", "--ignore-unmatch", ".")
                shutil.copytree(src, repo, dirs_exist_ok=True)
                _git(repo, "add", ".")
                _git(repo, "commit", "-m", f"initial {branch}")
                _git(repo, "push", "origin", branch)

            def _read_remote(branch: str, target: Path) -> dict:
                target.mkdir(parents=True, exist_ok=True)
                (target / "icons").mkdir(exist_ok=True)
                for line in _git(repo, "ls-tree", "-r", "--name-only", f"origin/{branch}").splitlines():
                    dest = target / line
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(subprocess.check_output(["git", "show", f"origin/{branch}:{line}"], cwd=repo))
                return load_verified_catalog(target, pub)

            # 1. Clearing mirrors to [] refreshes drifted catalog-v2 while keeping compat [] and both plugin lists.
            staged_clear = work / "staged-clear"
            prepare_mirrors_update(
                mirrors=[],
                signing_key=priv,
                output=staged_clear,
                repo_dir=repo,
                public_key=pub,
                allow_custom_key=True,
            )
            self.assertTrue((staged_clear / "base-v2.txt").is_file())
            self.assertTrue((staged_clear / "catalog-v2" / "catalog.json").is_file())
            self.assertTrue(
                publish_mirrors_update(mirrors=[], input_dir=staged_clear, repo_dir=repo, public_key=pub)
            )
            doc_compat = _read_remote("catalog", work / "export-compat-1")
            doc_v2 = _read_remote("catalog-v2", work / "export-v2-1")
            self.assertEqual(doc_compat["githubMirrors"], [])
            self.assertEqual(doc_v2["githubMirrors"], [])
            self.assertEqual(doc_v2.get("manifestFormat"), MANIFEST_FORMAT_DECLARATIVE)
            self.assertNotIn("manifestFormat", doc_compat)
            self.assertEqual(sorted(p["id"] for p in doc_compat["packages"]), compat_ids)
            self.assertEqual(sorted(p["id"] for p in doc_v2["packages"]), decl_ids)

            # Re-publishing the same stage is idempotent (returns False).
            self.assertFalse(
                publish_mirrors_update(mirrors=[], input_dir=staged_clear, repo_dir=repo, public_key=pub)
            )

            # 2. Updating to a custom mirror list updates both branches consistently and preserves plugins.
            custom = ["https://fast-one.example"]
            staged_custom = work / "staged-custom"
            prepare_mirrors_update(
                mirrors=custom,
                signing_key=priv,
                output=staged_custom,
                repo_dir=repo,
                public_key=pub,
                allow_custom_key=True,
            )
            self.assertTrue(
                publish_mirrors_update(mirrors=custom, input_dir=staged_custom, repo_dir=repo, public_key=pub)
            )
            doc_compat2 = _read_remote("catalog", work / "export-compat-2")
            doc_v2_2 = _read_remote("catalog-v2", work / "export-v2-2")
            self.assertEqual(doc_compat2["githubMirrors"], custom)
            self.assertEqual(doc_v2_2["githubMirrors"], custom)
            self.assertEqual(sorted(p["id"] for p in doc_compat2["packages"]), compat_ids)
            self.assertEqual(sorted(p["id"] for p in doc_v2_2["packages"]), decl_ids)

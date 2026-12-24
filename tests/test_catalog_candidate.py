"""Independent plugin publication against the previously signed raw market catalog."""

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from hub.manifest import load_verified_catalog
from hub.signing import SignatureError, ensure_signing_key, sign_detached
from scripts.build_catalog import build_plugin_bundle
from scripts.prepare_catalog_branch import (
    PLUGINS_RELEASE_TAG,
    make_batch_candidate,
    make_candidate,
    make_mirrors_candidate,
    verify_batch_candidate,
    verify_candidate,
    verify_mirrors_candidate,
)
from tests._helpers import REPO_ROOT, snapshot_tree


class CatalogCandidateTest(unittest.TestCase):
    def test_publish_one_plugin_preserves_other_release_and_rejects_replacement(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            key, pub = work / "private.pem", work / "public.pem"
            ensure_signing_key(key, pub, create=True)

            def build(pid, version):
                adapter = work / f"adapter-{pid}-{version}"
                shutil.copytree(REPO_ROOT / "adapters" / pid, adapter)
                spec = json.loads((adapter / "spec.json").read_bytes())
                spec["version"] = version
                (adapter / "spec.json").write_text(json.dumps(spec), encoding="utf-8")
                tag = f"plugin-{pid}-v{version}"
                built = work / f"build-{pid}-{version}"
                entry = build_plugin_bundle(adapter, built, key, release_tag=tag)
                return dict(tag=tag, asset=built / "bundles" / entry["assetName"], public_key=pub), entry

            def publish(release, entry, parent, name):
                candidate = work / name
                make_candidate(**release, current=parent, entry=entry, signing_key=key, output=candidate)
                verify_candidate(**release, current=parent, candidate=candidate)
                return candidate

            dm1, old = build("devicemanager", "1.0.0")
            single = publish(dm1, old, None, "first")
            docker, docker_entry = build("dockerctl", "2.0.0")
            two = publish(docker, docker_entry, single, "two")
            dm2, new = build("devicemanager", "1.1.0")
            updated = publish(dm2, new, two, "updated")

            self.assertEqual(json.loads((updated / "catalog.json").read_bytes())["packages"], [new, docker_entry])
            self.assertEqual((updated / docker_entry["icon"]).read_bytes(), (two / docker_entry["icon"]).read_bytes())
            retry = publish(dm2, new, updated, "retry")
            self.assertEqual(snapshot_tree(retry), snapshot_tree(updated))
            with self.assertRaisesRegex(ValueError, "newer version"):
                publish(dm1, old, updated, "downgrade")
            with self.assertRaisesRegex(ValueError, "newer version"):
                publish(dm2, {**new, "channel": "candidate"}, updated, "replacement")

            # Even a correctly signed candidate for this plugin may not remove another entry.
            stale = publish(dm2, new, single, "built-before-docker")
            with self.assertRaisesRegex(ValueError, "outside the published plugin"):
                verify_candidate(**dm2, current=two, candidate=stale)
            with self.assertRaisesRegex(ValueError, "(?i)release tag"):
                verify_candidate(**{**dm2, "tag": "plugin-devicemanager-v0.9.0"}, current=two, candidate=updated)
            with self.assertRaisesRegex(ValueError, "signed plugin package"):
                publish(dm2, {**new, "name": "different signed display name"}, two, "wrong-package")

            (updated / docker_entry["icon"]).write_bytes(b"replaced")
            with self.assertRaisesRegex(ValueError, "icon"):
                verify_candidate(**dm2, current=two, candidate=updated)
            other_key, other_pub = work / "other-private.pem", work / "other-public.pem"
            ensure_signing_key(other_key, other_pub, create=True)
            sign_detached(stale / "catalog.json", other_key, stale / "catalog.json.sig")
            with self.assertRaises(SignatureError):
                verify_candidate(**dm2, current=single, candidate=stale)

    def test_plugin_candidate_preserves_custom_github_mirrors_and_validates_schema(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            key, pub = work / "private.pem", work / "public.pem"
            ensure_signing_key(key, pub, create=True)

            def build(pid, version):
                adapter = work / f"adapter-{pid}-{version}"
                shutil.copytree(REPO_ROOT / "adapters" / pid, adapter)
                spec = json.loads((adapter / "spec.json").read_bytes())
                spec["version"] = version
                (adapter / "spec.json").write_text(json.dumps(spec), encoding="utf-8")
                tag = f"plugin-{pid}-v{version}"
                built = work / f"build-{pid}-{version}"
                entry = build_plugin_bundle(adapter, built, key, release_tag=tag)
                return dict(tag=tag, asset=built / "bundles" / entry["assetName"], public_key=pub), entry

            dm1, old = build("devicemanager", "1.0.0")
            first = work / "first"
            make_candidate(**dm1, current=None, entry=old, signing_key=key, output=first)
            custom_mirrors = ["https://custom-proxy.example", "https://backup-proxy.example"]
            updated_mirrors = work / "updated-mirrors"
            make_mirrors_candidate(
                current=first, github_mirrors=custom_mirrors, public_key=pub, signing_key=key, output=updated_mirrors
            )
            verify_mirrors_candidate(
                current=first, candidate=updated_mirrors, expected_mirrors=custom_mirrors, public_key=pub
            )
            dm2, new = build("devicemanager", "1.1.0")
            next_cat = work / "next"
            make_candidate(**dm2, current=updated_mirrors, entry=new, signing_key=key, output=next_cat)
            verify_candidate(**dm2, current=updated_mirrors, candidate=next_cat)
            self.assertEqual(load_verified_catalog(next_cat, pub)["githubMirrors"], custom_mirrors)

            # Invalid githubMirrors inside signed catalog.json must be rejected.
            bad_doc = json.loads((next_cat / "catalog.json").read_bytes())
            bad_doc["githubMirrors"] = ["http://insecure.example"]
            (next_cat / "catalog.json").write_text(json.dumps(bad_doc), encoding="utf-8")
            sign_detached(next_cat / "catalog.json", key, next_cat / "catalog.json.sig")
            with self.assertRaisesRegex(SignatureError, "githubMirrors"):
                load_verified_catalog(next_cat, pub)

    def test_rolling_plugins_batch_candidate_supports_multiple_plugins_and_guards_existing(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            key, pub = work / "private.pem", work / "public.pem"
            ensure_signing_key(key, pub, create=True)

            def build(pid, version, *, tag=PLUGINS_RELEASE_TAG):
                adapter = work / f"adapter-{pid}-{version}"
                shutil.copytree(REPO_ROOT / "adapters" / pid, adapter)
                spec = json.loads((adapter / "spec.json").read_bytes())
                spec["version"] = version
                (adapter / "spec.json").write_text(json.dumps(spec), encoding="utf-8")
                built = work / f"build-{pid}-{version}"
                entry = build_plugin_bundle(adapter, built, key, release_tag=tag)
                return entry, built / "bundles" / entry["assetName"]

            dm1, dm1_asset = build("devicemanager", "1.0.0")
            dk1, dk1_asset = build("dockerctl", "2.0.0")
            batch1 = work / "batch1"
            make_batch_candidate(
                current=None,
                items=[(dm1, dm1_asset), (dk1, dk1_asset)],
                tag=PLUGINS_RELEASE_TAG,
                public_key=pub,
                signing_key=key,
                output=batch1,
            )
            verify_batch_candidate(
                current=None,
                candidate=batch1,
                assets=[dm1_asset, dk1_asset],
                tag=PLUGINS_RELEASE_TAG,
                public_key=pub,
            )
            loaded = load_verified_catalog(batch1, pub)
            self.assertEqual([(p["id"], p["releaseTag"]) for p in loaded["packages"]],
                             [("devicemanager", "plugins"), ("dockerctl", "plugins")])

            # Idempotent retry preserves exact bytes.
            retry = work / "retry"
            make_batch_candidate(
                current=batch1,
                items=[(dm1, dm1_asset), (dk1, dk1_asset)],
                tag=PLUGINS_RELEASE_TAG,
                public_key=pub,
                signing_key=key,
                output=retry,
            )
            self.assertEqual(snapshot_tree(retry), snapshot_tree(batch1))

            # Updating one plugin in rolling release preserves the sibling sharing tag="plugins".
            dm2, dm2_asset = build("devicemanager", "1.1.0")
            single_update = work / "single-update"
            make_candidate(
                current=batch1, entry=dm2, asset=dm2_asset,
                tag=PLUGINS_RELEASE_TAG, public_key=pub, signing_key=key, output=single_update,
            )
            verify_candidate(
                current=batch1, candidate=single_update, asset=dm2_asset,
                tag=PLUGINS_RELEASE_TAG, public_key=pub,
            )
            self.assertEqual([(p["id"], p["version"]) for p in load_verified_catalog(single_update, pub)["packages"]],
                             [("devicemanager", "1.1.0"), ("dockerctl", "2.0.0")])

            # Reject downgrade, wrong tag, and unauthorized sibling modification.
            with self.assertRaisesRegex(ValueError, "newer version"):
                make_batch_candidate(
                    current=single_update, items=[(dm1, dm1_asset)],
                    tag=PLUGINS_RELEASE_TAG, public_key=pub, signing_key=key, output=work / "downgrade",
                )
            with self.assertRaisesRegex(ValueError, "Release tag"):
                verify_batch_candidate(
                    current=batch1, candidate=single_update, assets=[dm2_asset],
                    tag="v1.6.0", public_key=pub,
                )
            tampered = work / "tampered"
            shutil.copytree(single_update, tampered)
            doc = json.loads((tampered / "catalog.json").read_bytes())
            doc["packages"] = [p for p in doc["packages"] if p["id"] == "devicemanager"]
            (tampered / "icons" / "dockerctl.png").unlink()
            (tampered / "catalog.json").write_text(json.dumps(doc), encoding="utf-8")
            sign_detached(tampered / "catalog.json", key, tampered / "catalog.json.sig")
            with self.assertRaisesRegex(ValueError, "outside the published plugin"):
                verify_batch_candidate(
                    current=batch1, candidate=tampered, assets=[dm2_asset],
                    tag=PLUGINS_RELEASE_TAG, public_key=pub,
                )

    def test_batch_candidate_supports_mixed_rolling_and_legacy_policy_update(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            key, pub = work / "private.pem", work / "public.pem"
            ensure_signing_key(key, pub, create=True)

            def build(pid, version, tag):
                adapter = work / f"adapter-{pid}-{version}-{tag}"
                shutil.copytree(REPO_ROOT / "adapters" / pid, adapter)
                spec = json.loads((adapter / "spec.json").read_bytes())
                spec["version"] = version
                (adapter / "spec.json").write_text(json.dumps(spec), encoding="utf-8")
                built = work / f"build-{pid}-{version}-{tag}"
                entry = build_plugin_bundle(adapter, built, key, release_tag=tag)
                return entry, built / "bundles" / entry["assetName"]

            legacy_tag = "plugin-dockerctl-v2.0.0"
            dk_entry, dk_asset = build("dockerctl", "2.0.0", legacy_tag)
            dm1_entry, dm1_asset = build("devicemanager", "1.0.0", legacy_tag.replace("dockerctl-v2.0.0", "devicemanager-v1.0.0"))
            initial = work / "initial"
            make_batch_candidate(
                current=None,
                items=[(dk_entry, dk_asset), (dm1_entry, dm1_asset)],
                tag={"dockerctl": legacy_tag, "devicemanager": "plugin-devicemanager-v1.0.0"},
                public_key=pub,
                signing_key=key,
                output=initial,
            )

            dm2_entry, dm2_asset = build("devicemanager", "1.1.0", PLUGINS_RELEASE_TAG)
            dk_policy_entry = {**dk_entry, "suppressUpdate": True}
            tag_map = {"devicemanager": PLUGINS_RELEASE_TAG, "dockerctl": legacy_tag}
            mixed = work / "mixed"
            make_batch_candidate(
                current=initial,
                items=[(dm2_entry, dm2_asset), (dk_policy_entry, dk_asset)],
                tag=tag_map,
                public_key=pub,
                signing_key=key,
                output=mixed,
            )
            verify_batch_candidate(
                current=initial,
                candidate=mixed,
                assets=[dm2_asset, dk_asset],
                tag=tag_map,
                public_key=pub,
            )
            pkgs = {p["id"]: p for p in load_verified_catalog(mixed, pub)["packages"]}
            self.assertEqual(pkgs["devicemanager"]["releaseTag"], PLUGINS_RELEASE_TAG)
            self.assertEqual(pkgs["dockerctl"]["releaseTag"], legacy_tag)
            self.assertIs(pkgs["dockerctl"]["suppressUpdate"], True)

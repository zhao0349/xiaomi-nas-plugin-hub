"""Exercise the release workflow against a local git remote and signed distribution assets."""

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

from hub.signing import SignatureError, ensure_signing_key, public_key_der_sha256, sha256_digest, sign_detached
from scripts import publish_signed_release as workflow
from scripts import seed_hub_stable as seed
from scripts.build_catalog import build_plugin_bundle
from scripts.prepare_catalog_branch import make_candidate
from tests._helpers import REPO_ROOT


class PublishWorkflowTest(unittest.TestCase):
    def test_seed_legacy_release_without_replacing_public_assets(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            key, pem = base / "private.pem", base / workflow.PUBLIC_KEY
            fingerprint = ensure_signing_key(key, pem, create=True)
            tag = "v1.1.0"
            archive = base / workflow.BOOTSTRAP
            with tarfile.open(archive, "w:gz") as tar:
                for name, value in (("hub/VERSION", tag[1:]), ("hub/official-release-key.sha256", fingerprint)):
                    member = tarfile.TarInfo(name)
                    member.size = len(value)
                    tar.addfile(member, io.BytesIO(value.encode()))
            signature = base / (archive.name + ".sig")
            sign_detached(archive, key, signature)
            downloads = f"https://github.com/{seed.REPOSITORY}/releases/download/{tag}/"
            row = {"tag_name": tag, "draft": False, "prerelease": False, "assets": [
                {"name": p.name, "size": p.stat().st_size, "browser_download_url": downloads + p.name,
                 "digest": "sha256:" + sha256_digest(p), "state": "uploaded"} for p in (archive, signature, pem)]}

            def public_file(url, **kwargs):
                if url.startswith(downloads):
                    return (base / url.rsplit("/", 1)[1]).open("rb")
                return io.BytesIO(json.dumps(row if "/tags/" in url else [row]).encode())

            out = base / "signed"
            with patch.object(seed, "OFFICIAL", pem), patch.object(seed.urllib.request, "urlopen", side_effect=public_file):
                with patch("sys.argv", ["seed", "prepare", "--tag", tag, "--signing-key", str(key), "--output", str(out)]):
                    seed.main()
                self.assertEqual({p.name for p in out.iterdir()}, set(workflow.STABLE_FILES))
                key.unlink()  # The second job receives no private key.
                with (patch("sys.argv", ["seed", "publish", "--tag", tag, "--input", str(out)]),
                      patch.object(workflow, "promote_stable") as promote):
                    seed.main()
                    promote.assert_called_once_with(out, pem, seed.REPOSITORY, legacy_seed=True)
                    promote.reset_mock()
                    (out / workflow.SIGNATURE_NAME).write_bytes(b"broken signature")
                    with self.assertRaises(SignatureError):
                        seed.main()
                    promote.assert_not_called()

    def test_publish_then_advance_catalog_and_retry(self):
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

            def init(directory):
                directory.mkdir(exist_ok=True)
                git(directory, "init", "-q", "-b", "main")
                git(directory, "remote", "add", "origin", str(remote))

            init(source)
            private, public = base / "key.pem", base / "public.pem"
            ensure_signing_key(private, public, create=True)
            drafts = {}
            for plugin in ("dockerctl", "pcbackup"):
                adapter = REPO_ROOT / "adapters" / plugin
                spec = json.loads((adapter / "spec.json").read_bytes())
                tag = f"plugin-{plugin}-v{spec['version']}"
                entry = build_plugin_bundle(adapter, base / plugin, private, release_tag=tag)
                asset = base / plugin / "bundles" / entry["assetName"]
                candidate = base / f"index-{plugin}"
                make_candidate(current=None, entry=entry, asset=asset, tag=tag, public_key=public,
                               signing_key=private, output=candidate)
                init(candidate)
                git(candidate, "add", ".")
                git(candidate, "commit", "-qm", tag)
                git(candidate, "push", "-q", "origin", f"HEAD:refs/heads/catalog-candidates/{tag}")
                target = source / "adapters" / plugin
                target.mkdir(parents=True)
                shutil.copyfile(adapter / "spec.json", target / "spec.json")
                git(source, "add", ".")
                git(source, "commit", "-qm", plugin)
                git(source, "tag", tag)
                git(source, "push", "-q", "origin", f"refs/tags/{tag}")
                drafts[tag] = {"files": [asset], "draft": True, "sha": git(candidate, "rev-parse", "HEAD")}
            hub_version = "2.0.0"
            (source / "hub").mkdir()
            (source / "hub/VERSION").write_text(hub_version)
            git(source, "add", ".")
            git(source, "commit", "-qm", "Hub")
            hub_tag = "v" + hub_version
            git(source, "tag", hub_tag)
            git(source, "push", "-q", "origin", f"refs/tags/{hub_tag}")
            archive = base / workflow.BOOTSTRAP
            with tarfile.open(archive, "w:gz") as stream:
                for name, value in (("hub/VERSION", hub_version),
                                    ("hub/official-release-key.sha256", public_key_der_sha256(public))):
                    item = tarfile.TarInfo(name)
                    item.size = len(value)
                    stream.addfile(item, io.BytesIO(value.encode()))
            sig = base / (archive.name + ".sig")
            sign_detached(archive, private, sig)
            release_key = base / workflow.PUBLIC_KEY
            shutil.copyfile(public, release_key)
            workflow.prepare_stable_files(base, hub_version, private)
            drafts[hub_tag] = {"files": [archive, sig, *(base / n for n in workflow.STABLE_FILES)],
                               "draft": True, "sha": ""}
            first, stale, _ = drafts
            original_command = workflow.command

            def invoke(*args):
                if args[0] != "gh":
                    return original_command(*args)
                action, tag = args[2:4]
                release = drafts[tag]
                if action == "view":
                    return json.dumps({"tagName": tag, "targetCommitish": "main", "isDraft": release["draft"],
                                       "assets": [{"name": file.name} for file in release["files"]]})
                if action == "download":
                    for file in release["files"]:
                        shutil.copy2(file, args[args.index("--dir") + 1])
                elif action == "edit":
                    self.assertTrue(release["draft"])
                    self.assertIn("--latest=true" if tag == hub_tag else "--latest=false", args)
                    self.assertIn("--prerelease=false", args)
                    release["draft"] = False
                else:
                    self.fail(args)
                return ""

            def public_asset(url, **kwargs):
                if url.startswith("https://api.github.com/"):
                    rows = [{"tag_name": "plugin-foreign-v9.0.0", "draft": False, "prerelease": False},
                            {"tag_name": "v1.1.0", "draft": False, "prerelease": False},
                            {"tag_name": hub_tag, "draft": drafts[hub_tag]["draft"], "prerelease": False}]
                    return io.BytesIO(json.dumps(rows).encode())
                tag, name = url.rsplit("/", 2)[1:]
                self.assertFalse(drafts[tag]["draft"])
                return next(p for p in drafts[tag]["files"] if p.name == name).open("rb")

            def publish(tag):
                with tempfile.TemporaryDirectory(dir=base) as directory:
                    workflow.publish(tag, drafts[tag]["sha"], "owner/repo", public, Path(directory))

            with (contextlib.chdir(source), patch.object(workflow, "command", side_effect=invoke),
                  patch.object(workflow.urllib.request, "urlopen", side_effect=public_asset)):
                with patch.object(workflow, "confirm_public_assets", side_effect=TimeoutError):
                    with self.assertRaises(TimeoutError):
                        publish(hub_tag)
                self.assertIsNone(workflow.branch_head(workflow.STABLE_REF))
                publish(hub_tag)
                published_hub = workflow.branch_head(workflow.STABLE_REF)
                self.assertTrue(published_hub)
                self.assertEqual(set(git(source, "ls-tree", "--name-only", published_hub).splitlines()), set(workflow.STABLE_FILES))
                # A previously published layout may also carry the pinned public key.
                drafts[hub_tag]["files"].append(release_key)
                publish(hub_tag)
                self.assertEqual(workflow.branch_head(workflow.STABLE_REF), published_hub)
                other = base / "other-bootstrap"
                other.mkdir()
                (other / workflow.BOOTSTRAP).write_bytes(b"different archive at the same version")
                workflow.prepare_stable_files(other, hub_version, private)
                with self.assertRaisesRegex(ValueError, "existing Hub version"):
                    workflow.promote_stable(other, public, "owner/repo")
                for name in workflow.STABLE_FILES:
                    (other / name).unlink()
                workflow.prepare_stable_files(other, "1.1.0", private)
                workflow.promote_stable(other, public, "owner/repo")
                self.assertEqual(workflow.branch_head(workflow.STABLE_REF), published_hub)
                self.assertIsNone(workflow.branch_head(workflow.CATALOG_REF))
                with patch.object(workflow, "confirm_public_assets", side_effect=TimeoutError):
                    with self.assertRaises(TimeoutError):
                        publish(first)
                self.assertFalse(drafts[first]["draft"])
                self.assertIsNone(workflow.branch_head(workflow.CATALOG_REF))
                publish(first)
                self.assertEqual(workflow.branch_head(workflow.CATALOG_REF), drafts[first]["sha"])
                self.assertEqual(workflow.branch_head(workflow.STABLE_REF), published_hub)
                self.assertIsNone(workflow.branch_head(f"refs/heads/catalog-candidates/{first}"))
                publish(first)  # No temporary ref and no second release edit.
                with self.assertRaisesRegex(ValueError, "CATALOG_BASE_CHANGED"):
                    publish(stale)
                self.assertTrue(drafts[stale]["draft"])
                self.assertEqual(workflow.branch_head(workflow.CATALOG_REF), drafts[first]["sha"])

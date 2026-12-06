"""Check the public mirror's independent history and publication boundary with local Git repos."""

import base64
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from hub.signing import SignatureError, ensure_signing_key, sign_detached
from hub import stable_release
from scripts import mirror_gitee_repository as mirror


class RepositoryMirrorTest(unittest.TestCase):
    def test_retry_network_failure_with_credentials_scoped_to_the_push(self):
        cmd = ("push", mirror.GITEE + ".git", "HEAD:refs/heads/main")
        with (patch.dict("os.environ", GITEE_TOKEN="private-fixture", GIT_TRACE_CURL="1"),
              patch.object(mirror.time, "sleep"),
              patch.object(mirror.subprocess, "check_output",
                           side_effect=[subprocess.TimeoutExpired("git", 65), b"done"]) as run):
            self.assertEqual(mirror.git(".", *cmd, push=True), b"done")
            self.assertEqual(run.call_count, 2)
            argv = run.call_args.args[0]
            env = run.call_args.kwargs["env"]
            basic = base64.b64encode(b"zhao0349:private-fixture").decode()
            self.assertIn(f"--config-env=http.{mirror.GITEE}.git.extraHeader=XMHUB_GIT_AUTH", argv)
            self.assertIn("http.followRedirects=false", argv)
            self.assertNotIn("private-fixture", " ".join(argv))
            self.assertNotIn(basic, " ".join(argv))
            self.assertEqual(env["XMHUB_GIT_AUTH"], "Authorization: Basic " + basic)
            self.assertNotIn("GITEE_TOKEN", env)
            self.assertNotIn("GIT_TRACE_CURL", env)
            run.reset_mock()
            run.side_effect = subprocess.CalledProcessError(1, "git", stderr=b"rejected: non-fast-forward")
            with self.assertRaises(subprocess.CalledProcessError):
                mirror.git(".", *cmd, push=True)
            self.assertEqual(run.call_count, 1)

    def test_backfill_hub_stable_and_keep_last_verified_homepage_on_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            source, target, work = base / "source.git", base / "target.git", base / "work"
            for repo in (source, target, work):
                repo.mkdir()
                mirror.git(repo, "init", "-q", "-b", "main", *([] if repo == source else ["--bare"]))
            mirror.git(source, "config", "core.autocrlf", "false")
            mirror.git(source, "config", "user.name", "Fixture")
            mirror.git(source, "config", "user.email", "test@example.test")
            (source / "README.md").write_bytes(b"# Hub\n\nInstall the Hub.\n")
            mirror.git(source, "add", ".")
            mirror.git(source, "commit", "-qm", "Source")
            archive = base / stable_release.ARCHIVE_NAME
            archive.write_bytes(b"public signed bootstrap")
            private, public = base / "test.key", base / "test.pub"
            ensure_signing_key(private, public, create=True)
            data = source / stable_release.MANIFEST_NAME
            sig = source / stable_release.SIGNATURE_NAME

            def signed_version(version):
                data.write_bytes(stable_release.build_stable_release(version, archive))
                sign_detached(data, private, sig)
                mirror.git(source, "add", ".")
                mirror.git(source, "commit", "-qm", version)

            def asset(path):
                return {"name": path.name, "size": path.stat().st_size,
                        "digest": "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest(), "state": "uploaded"}

            release = {"tag_name": "v1.1.0", "prerelease": False, "assets": [asset(archive)]}
            stable = "refs/heads/hub-stable"
            with (patch.object(mirror, "GITHUB", str(source.with_suffix(""))),
                  patch.object(mirror, "GITEE", str(target.with_suffix(""))),
                  patch.object(mirror, "PUBLIC_KEY", public),
                  patch.dict("os.environ", GITEE_TOKEN="fixture"),
                  patch.object(mirror, "github_release", return_value=release),
                  patch.object(mirror, "verified_gitee_assets",
                               return_value={archive.name: archive.stat().st_size}) as verified,
                  patch.object(mirror, "check_public") as download):
                mirror.sync(work, "hub-stable", check=False)
                self.assertIsNone(mirror.head(work, str(target), "hub-stable"))
                mirror.sync(work, "main", check=False)
                self.assertNotIn(b"/releases/tag/", mirror.git(target, "show", "main:README.md"))
                mirror.git(source, "switch", "--quiet", "--orphan", "hub-stable")
                signed_version("1.1.0")
                mirror.sync(work, "hub-stable", check=False)
                download.assert_called_once_with(f"{mirror.GITEE}/releases/download/v1.1.0/{archive.name}", asset(archive))
                self.assertEqual(mirror.git(target, "rev-parse", stable + "^{tree}"),
                                 mirror.git(source, "rev-parse", stable + "^{tree}"))
                original = mirror.git(target, "rev-parse", stable)
                mirror.sync(work, "hub-stable", check=False)
                verified.assert_called_once_with("v1.1.0")
                self.assertEqual(download.call_count, 1)
                mirror.sync(work, "main", check=False)
                readme = mirror.git(target, "show", "main:README.md")
                self.assertIn(f"{mirror.GITEE}/releases/tag/v1.1.0".encode(), readme)

                signed_version("1.3.2")
                release.update(tag_name="v1.3.2", assets=[asset(archive), asset(data), asset(sig)])
                release["assets"][0]["digest"] = "sha256:" + "0" * 64
                with self.assertRaisesRegex(ValueError, "does not match"):
                    mirror.sync(work, "hub-stable", check=False)
                release["assets"][0] = asset(archive)
                download.side_effect = RuntimeError("Gitee attachment mismatch")
                with self.assertRaisesRegex(RuntimeError, "Gitee attachment mismatch"):
                    mirror.sync(work, "hub-stable", check=False)
                self.assertEqual(original, mirror.git(target, "rev-parse", stable))
                mirror.sync(work, "main", check=False)
                self.assertEqual(readme, mirror.git(target, "show", "main:README.md"))
                download.side_effect = None
                mirror.sync(work, "hub-stable", check=False)
                mirror.sync(work, "main", check=False)
                self.assertIn(f"{mirror.GITEE}/releases/tag/v1.3.2".encode(), mirror.git(target, "show", "main:README.md"))

                sig.write_bytes(b"broken signature")
                mirror.git(source, "commit", "-qam", "Corrupt upstream signature")
                with self.assertRaises(SignatureError):
                    mirror.sync(work, "hub-stable", check=False)
                (source / "unexpected").write_bytes(b"extra")
                mirror.git(source, "add", ".")
                mirror.git(source, "commit", "-qm", "Unexpected file")
                with self.assertRaisesRegex(ValueError, "must contain just"):
                    mirror.sync(work, "hub-stable", check=False)

    def test_only_publish_ready_signed_catalog_without_importing_source_history(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            source = base / "source.git"
            target = base / "target.git"
            work = base / "mirror"
            for repo in (source, target, work):
                repo.mkdir()
                mirror.git(repo, "init", "-q", "-b", "main", *([] if repo == source else ["--bare"]))
            mirror.git(source, "config", "core.autocrlf", "false")
            mirror.git(source, "config", "user.name", "Fixture")
            mirror.git(source, "config", "user.email", "test@example.test")
            readme = "# Hub\n\n[Install](docs/INSTALL.md) and [License](LICENSE)\n"
            (source / "README.md").write_text(readme, encoding="utf-8")
            (source / "LICENSE").write_bytes(b"License\n")
            (source / "source.py").write_bytes(b"pass\n")
            mirror.git(source, "add", ".")
            mirror.git(source, "commit", "-qm", "Project sources")
            mirror.git(source, "switch", "--quiet", "--orphan", "catalog")
            private, public = base / "test.key", base / "test.pub"
            ensure_signing_key(private, public, create=True)
            icon = source / "icons" / "demo.png"
            icon.parent.mkdir()
            icon.write_bytes(b"icon")
            asset = "demo-1.0.0.mihub"
            entry = dict(id="demo", version="1.0.0", icon="icons/demo.png", sha256="1" * 64,
                         iconSha256=hashlib.sha256(icon.read_bytes()).hexdigest(),
                         bundle="bundles/demo.zip", signature="bundles/demo.sig",
                         releaseTag="plugin-demo-v1.0.0", assetName=asset, assetSize=100)
            index = source / "catalog.json"
            index.write_text(json.dumps({"schemaVersion": 1, "packages": [entry]}), encoding="utf-8")
            sign_detached(index, private, source / "catalog.json.sig")
            mirror.git(source, "add", ".")
            mirror.git(source, "commit", "-qm", "Signed catalog")

            with (patch.object(mirror, "GITHUB", str(source.with_suffix(""))),
                  patch.object(mirror, "GITEE", str(target.with_suffix(""))),
                  patch.object(mirror, "PUBLIC_KEY", public),
                  patch.dict("os.environ", GITEE_TOKEN="fixture"),
                  patch.object(mirror, "verified_gitee_assets", return_value={}) as inventory):
                mirror.sync(work, "main", check=False)
                self.assertEqual(mirror.git(target, "ls-tree", "--name-only", "main").splitlines(), [b"LICENSE", b"README.md"])
                self.assertEqual(mirror.git(target, "rev-list", "--count", "main").strip(), b"1")
                result = mirror.git(target, "show", "main:README.md").decode()
                self.assertIn(f"[Install]({mirror.GITHUB}/blob/main/docs/INSTALL.md)", result)
                self.assertIn("[License](LICENSE)", result)
                self.assertIn(f"]({mirror.GITEE}/releases)", result)

                with self.assertRaisesRegex(ValueError, "verified release attachment"):
                    mirror.sync(work, "catalog", check=False)
                self.assertEqual(mirror.git(target, "branch", "--list", "catalog"), b"")
                inventory.return_value = {asset: 100}
                mirror.sync(work, "catalog", check=False)
                first = mirror.git(target, "rev-parse", "catalog")
                self.assertEqual(mirror.git(target, "rev-parse", "catalog^{tree}"), mirror.git(source, "rev-parse", "catalog^{tree}"))
                mirror.sync(work, "catalog", check=False)
                self.assertEqual(first, mirror.git(target, "rev-parse", "catalog"))
                (source / "catalog.json.sig").write_bytes(b"invalid signature")
                mirror.git(source, "commit", "-qam", "Broken upstream signature")
                with self.assertRaises(SignatureError):
                    mirror.sync(work, "catalog", check=False)
                self.assertEqual(first, mirror.git(target, "rev-parse", "catalog"))

    def test_legacy_git_credential_helper_fallback_scopes_to_gitee_host(self):
        sh_bin = shutil.which("sh") if os.name != "posix" else None
        if os.name != "posix" and not sh_bin:
            self.skipTest("POSIX sh required for legacy git credential helper fallback")
        cmd = ("push", mirror.GITEE + ".git", "HEAD:refs/heads/main")
        captured = {}

        def fake_check_output(argv, **kwargs):
            helper_args = [a for a in argv if a.startswith("credential.helper=") and len(a) > len("credential.helper=")]
            self.assertEqual(len(helper_args), 1)
            helper_path = Path(helper_args[0].split("=", 1)[1])
            self.assertTrue(helper_path.is_file())
            captured["helper_path"] = helper_path
            helper_prefix = [str(helper_path)] if os.name == "posix" else [sh_bin, str(helper_path)]
            env = kwargs["env"]
            self.assertNotIn("XMHUB_MIRROR_TOKEN", env)
            self.assertNotIn("GITEE_TOKEN", env)
            self.assertNotIn("GIT_TRACE", env)
            self.assertNotIn("legacy-fixture", " ".join(argv))
            self.assertIn("http.followRedirects=false", argv)
            ok = subprocess.run(
                [*helper_prefix, "get"],
                input=b"protocol=https\nhost=gitee.com\n\n",
                env=env, capture_output=True, check=True,
            )
            self.assertEqual(ok.stdout.decode("utf-8").replace("\r\n", "\n"), "username=zhao0349\npassword=legacy-fixture\n")
            other = subprocess.run(
                [*helper_prefix, "get"],
                input=b"protocol=https\nhost=other.example\n\n",
                env=env, capture_output=True, check=True,
            )
            self.assertEqual(other.stdout, b"")
            return b"done"

        with (patch.dict("os.environ", {"XMHUB_MIRROR_TOKEN": "legacy-fixture", "GIT_TRACE": "1"}),
              patch.object(mirror, "git_supports_config_env", return_value=False),
              patch.object(mirror.subprocess, "check_output", side_effect=fake_check_output)):
            self.assertEqual(mirror.git(".", *cmd, push=True), b"done")
        self.assertFalse(captured["helper_path"].exists())

    def test_sync_from_payload_promotes_branches_without_contacting_github(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            target = base / "target.git"
            work = base / "work"
            payload = base / "sync-payload"
            for repo in (target, work):
                repo.mkdir()
                mirror.git(repo, "init", "-q", "-b", "main", "--bare")

            private, public = base / "test.key", base / "test.pub"
            ensure_signing_key(private, public, create=True)

            main_dir = payload / "branches" / "main"
            main_dir.mkdir(parents=True)
            (main_dir / "README.md").write_text("# Hub\n\n[Guide](docs/INSTALL.md)\n", encoding="utf-8")
            (main_dir / "LICENSE").write_bytes(b"License\n")

            cat_dir = payload / "branches" / "catalog"
            (cat_dir / "icons").mkdir(parents=True)
            icon = cat_dir / "icons" / "demo.png"
            icon.write_bytes(b"icon-bytes")
            asset_name = "demo-1.0.0.mihub"
            entry = dict(
                id="demo", version="1.0.0", icon="icons/demo.png", sha256="1" * 64,
                iconSha256=hashlib.sha256(icon.read_bytes()).hexdigest(),
                bundle="bundles/demo.zip", signature="bundles/demo.sig",
                releaseTag="plugin-demo-v1.0.0", assetName=asset_name, assetSize=123,
            )
            (cat_dir / "catalog.json").write_text(json.dumps({"schemaVersion": 1, "packages": [entry]}), encoding="utf-8")
            sign_detached(cat_dir / "catalog.json", private, cat_dir / "catalog.json.sig")

            stable_dir = payload / "branches" / "hub-stable"
            stable_dir.mkdir(parents=True)
            archive = base / stable_release.ARCHIVE_NAME
            archive.write_bytes(b"bootstrap-archive")
            manifest_file = stable_dir / stable_release.MANIFEST_NAME
            sig_file = stable_dir / stable_release.SIGNATURE_NAME
            manifest_file.write_bytes(stable_release.build_stable_release("1.3.3", archive))
            sign_detached(manifest_file, private, sig_file)

            def asset_meta(path):
                return {"name": path.name, "size": path.stat().st_size,
                        "digest": "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest(),
                        "state": "uploaded",
                        "browser_download_url": f"https://github.com/{mirror.REPOSITORY}/releases/download/v1.3.3/{path.name}"}

            hub_rel = {"tag_name": "v1.3.3", "prerelease": False,
                       "assets": [asset_meta(archive), asset_meta(manifest_file), asset_meta(sig_file)]}
            request = {
                "schemaVersion": 1,
                "repository": mirror.REPOSITORY,
                "requestId": "req-payload-1",
                "branches": {"main": "1" * 40, "catalog": "2" * 40, "hub-stable": "3" * 40},
                "releases": [hub_rel],
            }
            (payload / "sync-request.json").write_text(json.dumps(request), encoding="utf-8")
            verified = {"plugin-demo-v1.0.0": {asset_name: 123},
                        "v1.3.3": {a["name"]: a["size"] for a in hub_rel["assets"]}}

            with (patch.object(mirror, "GITHUB", str(base / "nonexistent-github")),
                  patch.object(mirror, "GITEE", str(target.with_suffix(""))),
                  patch.object(mirror, "PUBLIC_KEY", public),
                  patch.dict("os.environ", {"XMHUB_MIRROR_TOKEN": "fixture"}),
                  patch.object(mirror, "github_release", side_effect=AssertionError("Must not call GitHub API")),
                  patch.object(mirror, "check_public") as cp):
                mirror.sync_from_payload(work, "catalog", payload, verified_inventory=verified, token="fixture")
                mirror.sync_from_payload(work, "hub-stable", payload, verified_inventory=verified, token="fixture")
                mirror.sync_from_payload(work, "main", payload, verified_inventory=verified, token="fixture")
                self.assertEqual(cp.call_count, 3)
                readme = mirror.git(target, "show", "main:README.md").decode("utf-8")
                self.assertIn(f"{mirror.GITEE}/releases/tag/v1.3.3", readme)
                self.assertIn(f"{mirror.GITHUB}/blob/main/docs/INSTALL.md", readme)
                (cat_dir / "catalog.json.sig").write_bytes(b"corrupt")
                with self.assertRaises(SignatureError):
                    mirror.sync_from_payload(work, "catalog", payload, verified_inventory=verified, token="fixture")


if __name__ == "__main__":
    unittest.main()

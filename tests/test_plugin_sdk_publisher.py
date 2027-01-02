"""Unit tests for plugin_sdk.publisher against a temporary bare Git remote."""
import argparse
import contextlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
import urllib.error
from unittest.mock import patch

from hub.manifest import load_verified_catalog
from hub.signing import ensure_signing_key
from plugin_sdk import cli as sdk_cli
from plugin_sdk import publisher
from plugin_sdk.scaffold import init_project


def _git(cwd: Path, *args: str) -> str:
    return subprocess.check_output(
        [
            "git",
            "-C",
            str(cwd),
            "-c",
            "user.name=Test Author",
            "-c",
            "user.email=author@example.test",
            "-c",
            "core.autocrlf=false",
            *args,
        ],
        text=True,
        encoding="utf-8",
    ).strip()


class _FakeReleases:
    """In-memory mock for `gh release` commands and public release downloads."""

    def __init__(self, releases: dict[str, dict] | None = None, asset_bytes: dict[tuple[str, str], bytes] | None = None):
        self.releases: dict[str, dict] = releases or {}
        self.asset_bytes: dict[tuple[str, str], bytes] = asset_bytes or {}
        self.gh_calls: list[list[str]] = []

    def handle_subprocess_run(self, orig_run):
        def _fake_run(cmd, *args, **kwargs):
            if cmd and cmd[0] == "gh":
                args_list = list(cmd)
                self.gh_calls.append(args_list)
                if args_list[1:3] == ["release", "view"]:
                    tag = args_list[3]
                    rel = self.releases.get(tag)
                    if rel is None:
                        return subprocess.CompletedProcess(cmd, 1, "", "release not found\n")
                    return subprocess.CompletedProcess(cmd, 0, json.dumps(rel), "")
                raise AssertionError(f"Unexpected gh subprocess.run command: {cmd}")
            return orig_run(cmd, *args, **kwargs)

        return _fake_run

    def handle_check_output(self, orig_check_output):
        def _fake_check_output(cmd, *args, **kwargs):
            if cmd and cmd[0] == "gh":
                args_list = list(cmd)
                self.gh_calls.append(args_list)
                sub = args_list[1:3]
                if sub == ["release", "create"]:
                    tag = args_list[3]
                    asset_path = Path(args_list[4])
                    data = asset_path.read_bytes()
                    self.asset_bytes[(tag, asset_path.name)] = data
                    self.releases[tag] = {
                        "isDraft": False,
                        "assets": [{"name": asset_path.name, "state": "uploaded"}],
                    }
                    return ""
                if sub == ["release", "download"]:
                    tag = args_list[3]
                    dest = Path(args_list[args_list.index("--dir") + 1])
                    rel = self.releases[tag]
                    for item in rel["assets"]:
                        name = item["name"]
                        (dest / name).write_bytes(self.asset_bytes[(tag, name)])
                    return ""
                if sub == ["release", "upload"]:
                    tag = args_list[3]
                    asset_path = Path(args_list[4])
                    data = asset_path.read_bytes()
                    self.asset_bytes[(tag, asset_path.name)] = data
                    self.releases[tag]["assets"].append({"name": asset_path.name, "state": "uploaded"})
                    return ""
                if sub == ["release", "edit"]:
                    tag = args_list[3]
                    if "--draft=false" in args_list:
                        self.releases[tag]["isDraft"] = False
                    return ""
                raise AssertionError(f"Unexpected gh check_output command: {cmd}")
            return orig_check_output(cmd, *args, **kwargs)

        return _fake_check_output

    def urlopen(self, url, timeout=60):
        tag, name = url.rsplit("/", 2)[1:]
        return io.BytesIO(self.asset_bytes[(tag, name)])


class PluginSdkPublisherTests(unittest.TestCase):
    REPO = "example/demoext"

    def _setup_workspace(self, root: Path):
        bare = root / "origin.git"
        project = root / "project"
        key = root / "signing.pem"
        pub = root / "signing.pub"
        subprocess.run(["git", "init", "--quiet", "--bare", str(bare)], check=True)
        ensure_signing_key(key, pub, create=True)

        init_project(
            argparse.Namespace(
                project=project,
                template="static",
                id="demoext",
                name="Demo Ext",
                plugin_id=59021,
                port=19891,
                source=f"https://github.com/{self.REPO}",
                author="Test Author",
            )
        )
        _git(project, "init", "--quiet", "-b", "main")
        _git(project, "remote", "add", "origin", str(bare))
        _git(project, "add", ".")
        _git(project, "commit", "--quiet", "-m", "Initial 0.1.0")
        _git(project, "push", "--quiet", "origin", "main")
        sha = _git(project, "rev-parse", "HEAD")
        return bare, project, key, pub, sha

    def _publish_env(self, bare: Path, sha: str) -> dict[str, str]:
        return {
            "GITHUB_REPOSITORY": self.REPO,
            "GITHUB_SHA": sha,
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": f"url.{bare.resolve().as_posix()}.insteadOf",
            "GIT_CONFIG_VALUE_0": f"https://github.com/{self.REPO}.git",
        }

    def _read_catalog_branch(self, bare: Path, pub: Path, scratch: Path) -> dict:
        verify_dir = scratch / "verify-catalog"
        if verify_dir.exists():
            shutil.rmtree(verify_dir)
        subprocess.run(
            ["git", "clone", "--quiet", "--branch", "catalog", str(bare), str(verify_dir)],
            check=True,
        )
        return load_verified_catalog(verify_dir, pub)

    def _run_publish(self, bare: Path, project: Path, key: Path, sha: str, fake: _FakeReleases, *, urlopen=None, sleep=None):
        orig_run = subprocess.run
        orig_check_output = subprocess.check_output
        stdout = io.StringIO()
        with (
            patch.dict(publisher.os.environ, self._publish_env(bare, sha)),
            patch.object(publisher.subprocess, "run", side_effect=fake.handle_subprocess_run(orig_run)),
            patch.object(publisher.subprocess, "check_output", side_effect=fake.handle_check_output(orig_check_output)),
            patch.object(publisher.urllib.request, "urlopen", side_effect=urlopen or fake.urlopen),
            patch.object(publisher.time, "sleep", side_effect=sleep) if sleep is not None else contextlib.nullcontext(),
            contextlib.redirect_stdout(stdout),
        ):
            publisher.publish(project, key)
        return stdout.getvalue()

    def test_normal_initial_publish(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bare, project, key, pub, sha = self._setup_workspace(root)
            fake = _FakeReleases()

            output = self._run_publish(bare, project, key, sha, fake)

            self.assertIn("https://github.com/example/demoext/releases/download/plugin-demoext-v0.1.0/demoext-0.1.0.mihub", output)
            self.assertIn("https://raw.githubusercontent.com/example/demoext/catalog/catalog.json", output)
            self.assertEqual(_git(bare, "rev-parse", "refs/tags/plugin-demoext-v0.1.0^{commit}"), sha)
            self.assertTrue(any(call[:3] == ["gh", "release", "create"] for call in fake.gh_calls))

            catalog = self._read_catalog_branch(bare, pub, root)
            self.assertEqual(catalog["name"], "Demo Ext")
            self.assertEqual(len(catalog["packages"]), 1)
            self.assertEqual(catalog["packages"][0]["id"], "demoext")
            self.assertEqual(catalog["packages"][0]["version"], "0.1.0")

    def test_annotated_tag_on_workflow_commit_succeeds_and_other_commit_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bare, project, key, pub, sha1 = self._setup_workspace(root)

            # Annotated tag on GITHUB_SHA: ls-remote returns the tag object OID, not sha1.
            tag1 = "plugin-demoext-v0.1.0"
            _git(project, "tag", "-a", tag1, "-m", "Annotated release 0.1.0")
            _git(project, "push", "--quiet", "origin", f"refs/tags/{tag1}")
            raw_ref_oid = _git(bare, "rev-parse", f"refs/tags/{tag1}")
            self.assertNotEqual(raw_ref_oid, sha1)

            fake = _FakeReleases()
            self._run_publish(bare, project, key, sha1, fake)
            catalog = self._read_catalog_branch(bare, pub, root)
            self.assertEqual(catalog["packages"][0]["version"], "0.1.0")

            # Annotated tag pointing to a different commit must be rejected with ValueError.
            meta_path = project / "plugin.json"
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            meta["version"] = "0.1.1"
            meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
            _git(project, "add", "plugin.json")
            _git(project, "commit", "--quiet", "-m", "Bump to 0.1.1")
            sha2 = _git(project, "rev-parse", "HEAD")
            self.assertNotEqual(sha1, sha2)

            tag2 = "plugin-demoext-v0.1.1"
            _git(project, "tag", "-a", tag2, sha1, "-m", "Annotated tag on wrong commit")
            _git(project, "push", "--quiet", "origin", f"refs/tags/{tag2}")

            with self.assertRaisesRegex(ValueError, "belongs to another commit"):
                self._run_publish(bare, project, key, sha2, fake)

    def test_draft_release_asset_state_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bare, project, key, pub, sha = self._setup_workspace(root)
            tag = "plugin-demoext-v0.1.0"
            asset_name = "demoext-0.1.0.mihub"

            # 1. Draft with unfinished "starter" asset must fail before calling gh release download.
            starter_fake = _FakeReleases(
                releases={
                    tag: {
                        "isDraft": True,
                        "assets": [{"name": asset_name, "state": "starter"}],
                    }
                }
            )
            with self.assertRaisesRegex(ValueError, "unexpected or unfinished assets"):
                self._run_publish(bare, project, key, sha, starter_fake)
            self.assertFalse(any(call[:3] == ["gh", "release", "download"] for call in starter_fake.gh_calls))

            # 2. Draft with unexpected asset name must also fail without downloading.
            unexpected_fake = _FakeReleases(
                releases={
                    tag: {
                        "isDraft": True,
                        "assets": [{"name": "other-0.1.0.mihub", "state": "uploaded"}],
                    }
                }
            )
            with self.assertRaisesRegex(ValueError, "unexpected or unfinished assets"):
                self._run_publish(bare, project, key, sha, unexpected_fake)
            self.assertFalse(any(call[:3] == ["gh", "release", "download"] for call in unexpected_fake.gh_calls))

            # 3. Draft with properly uploaded expected asset downloads, publishes, and updates catalog.
            prebuilt_dir = root / "prebuilt"
            prebuilt_asset = sdk_cli.pack(project, prebuilt_dir, key)
            ready_fake = _FakeReleases(
                releases={
                    tag: {
                        "isDraft": True,
                        "assets": [{"name": asset_name, "state": "uploaded"}],
                    }
                },
                asset_bytes={(tag, asset_name): prebuilt_asset.read_bytes()},
            )
            self._run_publish(bare, project, key, sha, ready_fake)
            self.assertTrue(any(call[:3] == ["gh", "release", "download"] for call in ready_fake.gh_calls))
            self.assertTrue(any(call[:3] == ["gh", "release", "edit"] for call in ready_fake.gh_calls))
            self.assertFalse(ready_fake.releases[tag]["isDraft"])
            catalog = self._read_catalog_branch(bare, pub, root)
            self.assertEqual(catalog["packages"][0]["version"], "0.1.0")

    def test_public_asset_confirmation_retries_and_validates_size_and_digest(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bare, project, key, pub, sha = self._setup_workspace(root)
            tag = "plugin-demoext-v0.1.0"
            asset_name = "demoext-0.1.0.mihub"

            # 1. Transient URLError and TimeoutError succeed on retry with exponential backoff.
            fake = _FakeReleases()
            attempts = {"count": 0}
            sleeps: list[int] = []

            def flaky_urlopen(url, timeout=60):
                attempts["count"] += 1
                if attempts["count"] == 1:
                    raise urllib.error.URLError("temporary CDN miss")
                if attempts["count"] == 2:
                    raise TimeoutError("timed out")
                return fake.urlopen(url, timeout=timeout)

            self._run_publish(bare, project, key, sha, fake, urlopen=flaky_urlopen, sleep=sleeps.append)
            self.assertEqual(attempts["count"], 3)
            self.assertEqual(sleeps, [1, 2])
            catalog = self._read_catalog_branch(bare, pub, root)
            self.assertEqual(catalog["packages"][0]["version"], "0.1.0")

            # 2. Oversized public response raises ValueError.
            good_bytes = fake.asset_bytes[(tag, asset_name)]
            with self.assertRaisesRegex(ValueError, "exceeds expected size"):
                self._run_publish(
                    bare,
                    project,
                    key,
                    sha,
                    fake,
                    urlopen=lambda url, timeout=60: io.BytesIO(good_bytes + b"!"),
                    sleep=lambda _: None,
                )

            # 3. Same-length tampered public response raises ValueError.
            tampered = bytes([good_bytes[0] ^ 0xFF]) + good_bytes[1:]
            with self.assertRaisesRegex(ValueError, "differs from the signed package"):
                self._run_publish(
                    bare,
                    project,
                    key,
                    sha,
                    fake,
                    urlopen=lambda url, timeout=60: io.BytesIO(tampered),
                    sleep=lambda _: None,
                )

            # 4. Exhausting all 5 attempts re-raises the transient error.
            exhaust_sleeps: list[int] = []

            def always_timeout(url, timeout=60):
                raise TimeoutError("still unavailable")

            with self.assertRaises(TimeoutError):
                self._run_publish(
                    bare,
                    project,
                    key,
                    sha,
                    fake,
                    urlopen=always_timeout,
                    sleep=exhaust_sleeps.append,
                )
            self.assertEqual(exhaust_sleeps, [1, 2, 4, 8])

    def test_preserves_existing_custom_catalog_name_on_migration(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bare, project, key, pub, _sha1 = self._setup_workspace(root)

            # Seed an existing catalog branch created via `xmhub-plugin catalog --name "Custom NAS Source"`.
            v1_asset = sdk_cli.pack(project, root / "v1-out", key)
            seed_dir = root / "seed-catalog"
            sdk_cli.publish_index([v1_asset], seed_dir, key, name="Custom NAS Source")
            _git(seed_dir, "init", "--quiet", "-b", "catalog")
            _git(seed_dir, "remote", "add", "origin", str(bare))
            _git(seed_dir, "add", ".")
            _git(seed_dir, "commit", "--quiet", "-m", "Seed custom catalog")
            _git(seed_dir, "push", "--quiet", "origin", "catalog")

            # Bump plugin to 0.2.0 and publish via automated publisher.
            meta_path = project / "plugin.json"
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            meta["version"] = "0.2.0"
            meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
            _git(project, "add", "plugin.json")
            _git(project, "commit", "--quiet", "-m", "Release 0.2.0")
            sha2 = _git(project, "rev-parse", "HEAD")

            fake = _FakeReleases()
            self._run_publish(bare, project, key, sha2, fake)

            catalog = self._read_catalog_branch(bare, pub, root)
            self.assertEqual(catalog["name"], "Custom NAS Source")
            self.assertEqual(len(catalog["packages"]), 1)
            self.assertEqual(catalog["packages"][0]["version"], "0.2.0")


if __name__ == "__main__":
    unittest.main()

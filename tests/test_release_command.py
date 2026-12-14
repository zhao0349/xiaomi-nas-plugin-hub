"""Run the maintainer command and its Actions consumer with an isolated Git remote."""

import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from hub.signing import ensure_signing_key, sha256_digest, sign_detached
from scripts import actions_release, download_plugin_sdk, publish_release as cli, publish_signed_release as workflow
from tests._helpers import REPO_ROOT


class ReleaseCommandTest(unittest.TestCase):
    def test_download_sdk_installs_verified_bytes_and_preserves_previous_tool_on_failure(self):
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp)
            version = "1.3.2"
            releases = work / "releases"
            release = releases / ("v" + version)
            release.mkdir(parents=True)
            archive, metadata, signature = (release / name for name in cli.sdk.release_names(version))
            private = work / "signing.pem"
            public_key_release = releases / "v1.1.0"
            public_key_release.mkdir()
            pin = ensure_signing_key(private, public_key_release / "repository-public.pem", create=True)
            cli.sdk.build(archive)
            record = cli.sdk.release_metadata(archive, version, "a" * 40, version)
            metadata.write_text(json.dumps(record), encoding="utf-8")
            sign_detached(metadata, private, signature)
            installed = work / "author-tool.pyz"
            with (patch.object(download_plugin_sdk, "RELEASES", releases.as_uri()),
                  patch.object(download_plugin_sdk, "PUBLIC_KEY_SHA256", pin)):
                self.assertEqual(download_plugin_sdk.download_sdk(version, installed), record)
                valid_archive = archive.read_bytes()
                self.assertEqual(installed.read_bytes(), valid_archive)
                installed.write_bytes(b"previous SDK")
                archive.write_bytes(b"modified archive")
                with self.assertRaises(ValueError):
                    download_plugin_sdk.download_sdk(version, installed)
                self.assertEqual(installed.read_bytes(), b"previous SDK")
                archive.write_bytes(valid_archive)
                for field in ("sourceCommit", "minHubVersion"):
                    incomplete = record.copy()
                    del incomplete[field]
                    metadata.write_text(json.dumps(incomplete), encoding="utf-8")
                    sign_detached(metadata, private, signature)
                    with self.subTest(missing=field), self.assertRaises(ValueError):
                        download_plugin_sdk.download_sdk(version, installed)
                    self.assertEqual(installed.read_bytes(), b"previous SDK")

    def test_partial_hub_draft_only_uploads_missing_matching_assets(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            archive, signature = work / cli.ARCHIVE_NAME, work / cli.SIGNATURE_NAME
            private = work / "key.pem"
            pinned = work / ".github/release-signing.pub"
            ensure_signing_key(private, pinned, create=True)
            archive.write_bytes(b"original compiled archive")
            sign_detached(archive, private, signature)
            retained = work / "retained"
            retained.mkdir()
            shutil.copy(archive, retained)
            uploaded = []

            def gh(*args):
                if args[2] == "download":
                    shutil.copy(retained / args[args.index("--pattern") + 1], args[args.index("--dir") + 1])
                else:
                    self.assertEqual(args[2], "upload")
                    self.assertNotIn("--clobber", args)
                    uploaded.extend(args[6:])

            release = {"isDraft": True, "assets": [{"name": archive.name, "state": "uploaded"}]}
            assets = [archive, signature]
            with patch.object(cli, "REPO_ROOT", work), patch.object(cli, "output", side_effect=gh):
                cli.stage_assets("v2.0.0", "commit", release, assets, "title", "notes")
                self.assertEqual(uploaded, [signature])
                (retained / archive.name).write_bytes(b"conflicting draft archive")
                with self.assertRaisesRegex(ValueError, "does not match"):
                    cli.stage_assets("v2.0.0", "commit", release, assets, "title", "notes")
                self.assertEqual(uploaded, [signature])

    def test_concurrent_plugin_commands_rebase_signed_index_and_reuse_public_assets(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            source, remote = work / "src", work / "remote.git"
            source.mkdir()
            for directory in ("scripts", "hub", "plugin_sdk", "adapters/devicemanager", "adapters/dockerctl", "adapters/pcbackup",
                              "adapters/hub-store", "adapters/hub-restore"):
                shutil.copytree(REPO_ROOT / directory, source / directory,
                                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            for name in ("LICENSE", "COPYING.md", ".gitattributes"):
                shutil.copyfile(REPO_ROOT / name, source / name)
            private = work / "signing.pem"
            public = source / ".github/release-signing.pub"
            ensure_signing_key(private, public, create=True)
            git = cli.git
            git(work, "init", "-q", "--bare", str(remote))
            git(source, "init", "-q", "-b", "main")
            git(source, "remote", "add", "origin", str(remote))
            git(source, "add", ".")
            git(source, "-c", "user.name=Fixture", "-c", "user.email=test@example.test", "commit", "-qm", "source")
            git(source, "push", "-q", "origin", "main")
            github_url = f"https://github.com/{cli.REPOSITORY}.git"

            def local_git(cwd, *args):
                if args == ("remote", "get-url", "--push", "origin"):
                    return github_url
                return git(cwd, *(str(remote) if arg == github_url else arg for arg in args))

            releases, conclusions, builds, attempts = {}, {}, [], []
            stale_candidates = []
            interrupt_first_dispatch = True
            real_run = subprocess.run

            def command(*args):
                with patch.object(sys, "argv", ["publish_release.py", *args, "--signing-key", str(private)]):
                    self.assertEqual(cli.main(), 0)

            def public_url(url, **_):
                if url.startswith("https://api.github.com/"):
                    rows = [{"tag_name": k, "draft": v["isDraft"], "prerelease": False} for k, v in releases.items()]
                    return io.BytesIO(json.dumps(rows).encode())
                tag, name = url.rsplit("/", 2)[1:]
                self.assertFalse(releases[tag]["isDraft"])
                return (work / tag / name).open("rb")

            def run(argv, **kwargs):
                nonlocal interrupt_first_dispatch
                if argv[0] != "gh":
                    if argv[0] == sys.executable and len(argv) > 1 and argv[1] in (
                            "scripts/build_catalog.py", "scripts/build_bootstrap.py"):
                        builds.append(argv[1])
                    return real_run(argv, **kwargs)
                result, rc, error = "", 0, ""
                action = tuple(argv[1:3])
                if action == ("repo", "view"):
                    result = "main"
                elif argv[1] == "release":
                    verb, tag = argv[2:4]
                    files = work / tag
                    if verb == "create":
                        files.mkdir()
                        for arg in argv:
                            if isinstance(arg, Path):
                                shutil.copyfile(arg, files / arg.name)
                        releases[tag] = {"tagName": tag, "targetCommitish": argv[argv.index("--target") + 1],
                                         "isDraft": True, "assets": [{"name": p.name, "state": "uploaded",
                                                                      "digest": "sha256:" + sha256_digest(p)}
                                                                    for p in files.iterdir()]}
                    elif verb == "view":
                        if tag in releases:
                            result = json.dumps(releases[tag])
                        else:
                            rc, error = 1, "release not found"
                    elif verb == "download":
                        for file in files.iterdir():
                            shutil.copy2(file, argv[argv.index("--dir") + 1])
                    elif verb == "edit":
                        releases[tag]["isDraft"] = False
                    else:
                        self.fail(f"Unexpected release command {argv}")
                elif argv[1] == "api":
                    inputs = json.loads(kwargs["input"])["inputs"]
                    tag, sha = inputs["tag"], inputs["candidate"]
                    if interrupt_first_dispatch:
                        interrupt_first_dispatch = False
                        raise RuntimeError("Simulated dispatch interruption after creating the draft")
                    # Both commands have signed from the same parent before either dispatch finishes.
                    if not attempts and tag.startswith("plugin-devicemanager-"):
                        attempts.append((tag, sha))
                        command("plugin", "dockerctl")
                    else:
                        attempts.append((tag, sha))
                    run_id = str(len(conclusions) + 1)
                    with tempfile.TemporaryDirectory(dir=work) as scratch:
                        try:
                            workflow.publish(tag, sha, cli.REPOSITORY, public, Path(scratch))
                        except ValueError as exc:
                            if "CATALOG_BASE_CHANGED" not in str(exc):
                                raise
                            stale_candidates.append(sha)
                            conclusions[run_id] = "failure"
                        else:
                            conclusions[run_id] = "success"
                    result = json.dumps({"workflow_run_id": int(run_id), "html_url": "https://example.test/run/" + run_id})
                elif action == ("run", "watch"):
                    rc = int(conclusions[argv[3]] != "success")
                elif action == ("run", "view"):
                    result = conclusions[argv[3]]
                else:
                    self.fail(f"Unexpected GitHub command {argv}")
                if rc and kwargs.get("check"):
                    raise subprocess.CalledProcessError(rc, argv, result, error)
                return subprocess.CompletedProcess(argv, rc, stdout=result, stderr=error)

            with (contextlib.chdir(source), patch.object(cli, "REPO_ROOT", source),
                  patch.object(cli, "git", side_effect=local_git), patch.object(subprocess, "run", side_effect=run),
                  patch.object(workflow.urllib.request, "urlopen", side_effect=public_url),
                  patch.dict(os.environ, {"GIT_ALLOW_PROTOCOL": "file"})):
                with self.assertRaises(SystemExit):
                    command("plugin", "devicemanager")
                self.assertTrue(next(iter(releases.values()))["isDraft"])
                command("plugin", "devicemanager")
                self.assertEqual(len(stale_candidates), 1)
                self.assertEqual(len(attempts), 3)
                self.assertEqual(attempts[0][0], attempts[-1][0])
                self.assertNotEqual(attempts[0][1], attempts[-1][1])
                current = git(remote, "rev-parse", "refs/heads/catalog")
                catalog = json.loads(git(remote, "show", "refs/heads/catalog:catalog.json"))
                self.assertEqual([p["id"] for p in catalog["packages"]], ["dockerctl", "devicemanager"])
                self.assertEqual(git(remote, "rev-parse", current + "^"), attempts[1][1])
                self.assertEqual(git(remote, "for-each-ref", "refs/heads/catalog-candidates/"), "")
                command("plugin", "devicemanager")
                command("plugin", "devicemanager")
                self.assertEqual(git(remote, "rev-parse", "refs/heads/catalog"), current)
                self.assertEqual(len(attempts), 3)
                command("hub")
                hub_tag = "v" + (source / "hub/VERSION").read_text().strip()
                self.assertEqual({p.name for p in (work / hub_tag).iterdir()},
                                 {cli.ARCHIVE_NAME, cli.SIGNATURE_NAME,
                                  *workflow.STABLE_FILES,
                                  *cli.sdk.release_names(hub_tag[1:])})
                sdk_name = cli.sdk.release_names(hub_tag[1:])[0]
                subprocess.run([sys.executable, str(work / hub_tag / sdk_name), "--help"],
                               check=True, cwd=work, stdout=subprocess.DEVNULL)
                self.assertFalse(releases[hub_tag]["isDraft"])
                self.assertEqual(git(remote, "rev-parse", "refs/heads/catalog"), current)
                self.assertEqual(builds, ["scripts/build_catalog.py"] * 2 + ["scripts/build_bootstrap.py"])
                # The protected Actions signer stages only public files for a separate publishing job.
                with patch.object(actions_release, "ROOT", source), patch.object(actions_release, "OFFICIAL", public):
                    commit = git(source, "rev-parse", "HEAD")
                    with patch("scripts.build_bootstrap.REPO_ROOT", source), tempfile.TemporaryDirectory(dir=work) as scratch:
                        hub_stage = work / "rehearsed-hub"
                        actions_release.assemble(argparse.Namespace(target="hub", output=hub_stage, signing_key=private,
                                                                    rehearsal=True), commit, Path(scratch))
                        record = workflow.verify_stable_files(hub_tag[1:], hub_stage / "assets" / cli.ARCHIVE_NAME,
                                                              hub_stage / "assets" / workflow.MANIFEST_NAME,
                                                              hub_stage / "assets" / workflow.SIGNATURE_NAME, public)
                        self.assertEqual(record["releaseTag"], hub_tag)
                    for attempt in (1, 2):
                        staged = work / f"signed-{attempt}"
                        args = argparse.Namespace(target="pcbackup", output=staged, signing_key=private,
                                                  rehearsal=False, rclone_bin=None, mibee_nvr_bin=None)
                        with tempfile.TemporaryDirectory(dir=work) as sign, tempfile.TemporaryDirectory(dir=work) as post:
                            actions_release.assemble(args, commit, Path(sign))
                            actions_release.publish("pcbackup", commit, staged, Path(post))
                        if attempt == 1:
                            published = git(remote, "rev-parse", "refs/heads/catalog")
                    self.assertEqual(git(remote, "rev-parse", "refs/heads/catalog"), published)
                    catalog = json.loads(git(remote, "show", "refs/heads/catalog:catalog.json"))
                    self.assertEqual([p["id"] for p in catalog["packages"]], ["dockerctl", "devicemanager", "pcbackup"])

    def test_release_info_embeds_per_component_release_notes_when_present(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp)
            (source / "hub").mkdir()
            (source / "hub/VERSION").write_text("1.4.1\n", encoding="ascii")
            (source / "adapters/nvr").mkdir(parents=True)
            (source / "adapters/nvr/spec.json").write_text(
                json.dumps({"id": "nvr", "name": "摄像头录像", "version": "0.1.2"}, ensure_ascii=False),
                encoding="utf-8",
            )
            (source / "adapters/webdav").mkdir(parents=True)
            (source / "adapters/webdav/spec.json").write_text(
                json.dumps({"id": "webdav", "name": "WebDAV 文件桥", "version": "0.2.5"}, ensure_ascii=False),
                encoding="utf-8",
            )
            releases_dir = source / "docs/releases"
            releases_dir.mkdir(parents=True)
            (releases_dir / "v1.4.1.md").write_text("### Hub 更新\n\n- 优化诊断导出\n", encoding="utf-8")
            (releases_dir / "plugin-nvr-v0.1.2.md").write_text("### 更新内容\n\n- 新增抓拍\n", encoding="utf-8")

            hub_tag, _, _, hub_notes = cli.release_info(source, "hub", "abc1234")
            self.assertEqual(hub_tag, "v1.4.1")
            self.assertIn("### Hub 更新\n\n- 优化诊断导出", hub_notes)

            nvr_tag, _, _, nvr_notes = cli.release_info(source, "nvr", "abc1234")
            self.assertEqual(nvr_tag, "plugin-nvr-v0.1.2")
            self.assertIn("### 更新内容\n\n- 新增抓拍", nvr_notes)

            dav_tag, _, _, dav_notes = cli.release_info(source, "webdav", "abc1234")
            self.assertEqual(dav_tag, "plugin-webdav-v0.2.5")
            self.assertIn("可在社区市场中安装或更新", dav_notes)
            self.assertIn("archive/refs/tags/plugin-webdav-v0.2.5.zip", dav_notes)

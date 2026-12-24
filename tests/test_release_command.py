"""Exercise actions_release and download_plugin_sdk against an isolated Git remote."""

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
from scripts import actions_release, build_plugin_sdk as sdk, download_plugin_sdk, publish_signed_release as workflow
from scripts.build_pcbackup_companion import package_and_sign_companion_dir
from scripts.verify_pcbackup_companion import verify_companion_release
from tests._helpers import REPO_ROOT


class ReleaseCommandTest(unittest.TestCase):
    def test_download_sdk_supports_standalone_two_asset_and_legacy_fallback(self):
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp)
            releases = work / "releases"
            private = work / "signing.pem"
            public_key_release = releases / "v1.1.0"
            public_key_release.mkdir(parents=True)
            pin = ensure_signing_key(private, public_key_release / "repository-public.pem", create=True)

            # 1. Standalone sdk-v1.6.0 (2 files: .pyz + .pyz.sig)
            sdk_ver = (REPO_ROOT / sdk.VERSION_PATH).read_text(encoding="ascii").strip()
            sdk_rel = releases / f"sdk-v{sdk_ver}"
            sdk_rel.mkdir(parents=True)
            archive, archive_sig = (sdk_rel / name for name in sdk.release_names(sdk_ver))
            sdk.build(archive)
            sign_detached(archive, private, archive_sig)
            installed = work / "author-tool.pyz"
            with (patch.object(download_plugin_sdk, "RELEASES", releases.as_uri()),
                  patch.object(download_plugin_sdk, "PUBLIC_KEY_SHA256", pin)):
                rec = download_plugin_sdk.download_sdk(sdk_ver, installed)
                self.assertEqual(rec["releaseTag"], f"sdk-v{sdk_ver}")
                self.assertEqual(rec["version"], sdk_ver)
                self.assertEqual(rec["sha256"], sha256_digest(archive))
                self.assertEqual(installed.read_bytes(), archive.read_bytes())
                # Tamper preserves previously installed SDK.
                valid_bytes = archive.read_bytes()
                installed.write_bytes(b"previous SDK")
                archive.write_bytes(b"modified archive")
                with self.assertRaises(subprocess.CalledProcessError):
                    download_plugin_sdk.download_sdk(sdk_ver, installed)
                self.assertEqual(installed.read_bytes(), b"previous SDK")
                archive.write_bytes(valid_bytes)

                # 2. Legacy v1.3.2 fallback (3 files: .pyz + .json + .json.sig)
                legacy_ver = "1.3.2"
                legacy_rel = releases / f"v{legacy_ver}"
                legacy_rel.mkdir(parents=True)
                l_arch, l_meta, l_sig = (legacy_rel / name for name in sdk.legacy_release_names(legacy_ver))
                sdk.build(l_arch)
                l_record = sdk.release_metadata(l_arch, legacy_ver, "a" * 40, legacy_ver)
                l_meta.write_text(json.dumps(l_record), encoding="utf-8")
                sign_detached(l_meta, private, l_sig)
                self.assertEqual(download_plugin_sdk.download_sdk(legacy_ver, installed), l_record)
                self.assertEqual(installed.read_bytes(), l_arch.read_bytes())
                installed.write_bytes(b"previous SDK")
                for field in ("sourceCommit", "minHubVersion"):
                    incomplete = l_record.copy()
                    del incomplete[field]
                    l_meta.write_text(json.dumps(incomplete), encoding="utf-8")
                    sign_detached(l_meta, private, l_sig)
                    with self.subTest(missing=field), self.assertRaises(ValueError):
                        download_plugin_sdk.download_sdk(legacy_ver, installed)
                    self.assertEqual(installed.read_bytes(), b"previous SDK")

    def test_select_obsolete_plugin_assets_keeps_active_and_latest_two(self):
        assets = [
            "devicemanager-1.0.0.mihub",
            "devicemanager-1.0.1.mihub",
            "devicemanager-1.0.2.mihub",
            "devicemanager-1.0.3-rc.1.mihub",
            "115sync-0.1.10.mihub",
            "115sync-0.1.11.mihub",
            "115sync-0.1.12.mihub",
            "unrelated-notes.txt",
        ]
        active = {
            "devicemanager": "devicemanager-1.0.1.mihub",
            "115sync": "115sync-0.1.12.mihub",
        }
        # devicemanager keeps active (1.0.1) + highest version (1.0.3-rc.1); drops 1.0.0 and 1.0.2.
        # 115sync keeps 0.1.12 and 0.1.11; drops 0.1.10.
        obsolete = actions_release.select_obsolete_plugin_assets(assets, active, keep=2)
        self.assertEqual(obsolete, ["115sync-0.1.10.mihub", "devicemanager-1.0.0.mihub", "devicemanager-1.0.2.mihub"])

    def test_partial_hub_draft_only_uploads_missing_matching_assets(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            archive, signature = work / actions_release.ARCHIVE_NAME, work / actions_release.SIGNATURE_NAME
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
            with patch.object(actions_release, "OFFICIAL", pinned), patch.object(actions_release, "output", side_effect=gh):
                actions_release.stage_assets("v2.0.0", "commit", release, [archive, signature], "title", "notes")
                self.assertEqual(uploaded, [signature])
                (retained / archive.name).write_bytes(b"conflicting draft archive")
                with self.assertRaisesRegex(ValueError, "does not match"):
                    actions_release.stage_assets("v2.0.0", "commit", release, [archive, signature], "title", "notes")
                self.assertEqual(uploaded, [signature])

    def test_actions_release_hub_sdk_companion_and_rolling_plugins(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            source, remote = work / "src", work / "remote.git"
            source.mkdir()
            for directory in ("scripts", "hub", "plugin_sdk", "companion", "adapters/devicemanager",
                              "adapters/dockerctl", "adapters/pcbackup", "adapters/hub-store", "adapters/hub-restore"):
                shutil.copytree(REPO_ROOT / directory, source / directory,
                                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            for name in ("LICENSE", "COPYING.md", ".gitattributes"):
                shutil.copyfile(REPO_ROOT / name, source / name)
            (source / "docs/releases").mkdir(parents=True)
            (source / "docs/releases/plugin-dockerctl-v1.0.3.md").write_text("- 改进 Compose 提示\n", encoding="utf-8")
            (source / "docs/releases/v1.6.0.md").write_text("- Hub 精简发版\n", encoding="utf-8")

            private = work / "signing.pem"
            public = source / ".github/release-signing.pub"
            ensure_signing_key(private, public, create=True)

            def git_raw(cwd, *args):
                return subprocess.check_output(
                    ["git", "-c", "core.autocrlf=false", "-c", "user.name=Fixture",
                     "-c", "user.email=test@example.test", *args],
                    cwd=cwd, text=True, encoding="utf-8",
                ).strip()

            git_raw(work, "init", "-q", "--bare", str(remote))
            git_raw(source, "init", "-q", "-b", "main")
            git_raw(source, "remote", "add", "origin", str(remote))
            git_raw(source, "add", ".")
            git_raw(source, "commit", "-qm", "initial")
            git_raw(source, "push", "-q", "origin", "main")
            commit1 = git_raw(source, "rev-parse", "HEAD")

            releases: dict[str, dict] = {}
            deleted_assets: list[tuple[str, str]] = []

            def _record_dir(tag: str) -> Path:
                d = work / "gh-releases" / tag
                d.mkdir(parents=True, exist_ok=True)
                return d

            def fake_output(*args, cwd=source, stdin=None):
                if args[0] == "git":
                    return git_raw(cwd, *args[1:])
                if args[0] == "gh" and args[1] == "release":
                    verb, tag = args[2], args[3]
                    rdir = _record_dir(tag)
                    if verb == "create":
                        body = args[args.index("--notes") + 1]
                        is_draft = "--draft" in args
                        files = [a for a in args if isinstance(a, Path)]
                        for f in files:
                            shutil.copyfile(f, rdir / f.name)
                        releases[tag] = {
                            "tagName": tag,
                            "targetCommitish": args[args.index("--target") + 1] if "--target" in args else commit1,
                            "isDraft": is_draft,
                            "body": body,
                            "assets": [{"name": p.name, "state": "uploaded",
                                        "digest": "sha256:" + sha256_digest(p)} for p in rdir.iterdir()],
                        }
                        return ""
                    if verb == "upload":
                        files = [a for a in args if isinstance(a, Path)]
                        for f in files:
                            shutil.copyfile(f, rdir / f.name)
                        existing_names = {a["name"] for a in releases[tag]["assets"]}
                        for f in files:
                            if f.name not in existing_names:
                                releases[tag]["assets"].append({
                                    "name": f.name, "state": "uploaded", "digest": "sha256:" + sha256_digest(f),
                                })
                        return ""
                    if verb == "edit":
                        if "--draft=false" in args:
                            releases[tag]["isDraft"] = False
                        if "--notes" in args:
                            releases[tag]["body"] = args[args.index("--notes") + 1]
                        return ""
                    if verb == "download":
                        dest = Path(args[args.index("--dir") + 1])
                        dest.mkdir(parents=True, exist_ok=True)
                        if "--pattern" in args:
                            pat = args[args.index("--pattern") + 1]
                            shutil.copy2(rdir / pat, dest / pat)
                        else:
                            for f in rdir.iterdir():
                                shutil.copy2(f, dest / f.name)
                        return ""
                    if verb == "delete-asset":
                        name = args[4]
                        deleted_assets.append((tag, name))
                        (rdir / name).unlink(missing_ok=True)
                        releases[tag]["assets"] = [a for a in releases[tag]["assets"] if a["name"] != name]
                        return ""
                raise AssertionError(f"Unexpected output() call: {args}")

            def fake_existing(tag: str):
                return json.loads(json.dumps(releases[tag])) if tag in releases else None

            def public_url(url: str, **_):
                if url.startswith("https://api.github.com/"):
                    rows = [{"tag_name": k, "draft": v["isDraft"], "prerelease": False} for k, v in releases.items()]
                    return io.BytesIO(json.dumps(rows).encode())
                tag, name = url.rsplit("/", 2)[1:]
                self.assertFalse(releases[tag]["isDraft"])
                return (work / "gh-releases" / tag / name).open("rb")

            # Prepare a temporary Windows companion ZIP for testing companion assembly/publish.
            onedir = work / "comp-onedir" / "xiaomi-pcbackup-companion"
            (onedir / "_internal").mkdir(parents=True)
            (onedir / "_internal" / "companion_meta.json").write_text('{"ok": true}', encoding="utf-8")
            (onedir / "xiaomi-pcbackup-companion.exe").write_bytes(b"MZ-gui")
            (onedir / "xiaomi-pcbackup-cli.exe").write_bytes(b"MZ-cli")
            comp_temp_dir = work / "comp-temp"
            comp_key = work / "comp-temp.pem"
            comp_doc = package_and_sign_companion_dir(
                onedir_path=onedir, output_dir=comp_temp_dir, signing_key=comp_key, create_key=True,
                version=actions_release.COMPANION_VERSION, signing_mode="ci-ephemeral-test-key",
            )
            comp_zip = comp_temp_dir / comp_doc["artifact"]["filename"]

            def run_stage(target: str, commit: str, *, rehearsal: bool = False, extra: dict | None = None,
                          label: str = ""):
                stage = work / f"stage-{target}-{label or commit[:7]}-{'r' if rehearsal else 'p'}"
                ns = argparse.Namespace(
                    target=target, output=stage, signing_key=private, rehearsal=rehearsal,
                    companion_zip=comp_zip if target == "windows-companion" else None,
                    rclone_bin=None, mibee_nvr_bin=None,
                )
                with tempfile.TemporaryDirectory(dir=work) as s_tmp:
                    actions_release.assemble(ns, commit, Path(s_tmp))
                if not rehearsal:
                    with tempfile.TemporaryDirectory(dir=work) as p_tmp:
                        actions_release.publish(target, commit, stage, Path(p_tmp))
                return stage

            with (contextlib.chdir(source),
                  patch.object(actions_release, "ROOT", source),
                  patch.object(actions_release, "OFFICIAL", public),
                  patch.object(actions_release, "ALL_PLUGIN_IDS", ["devicemanager", "dockerctl", "pcbackup"]),
                  patch.object(actions_release, "output", side_effect=fake_output),
                  patch.object(actions_release, "existing_release", side_effect=fake_existing),
                  patch.object(workflow.urllib.request, "urlopen", side_effect=public_url),
                  patch("scripts.build_bootstrap.REPO_ROOT", source),
                  patch("scripts.build_catalog.REPO_ROOT", source),
                  patch("scripts.build_catalog.ALL_PLUGIN_IDS", ["devicemanager", "dockerctl", "pcbackup"]),
                  patch.dict(os.environ, {"GIT_ALLOW_PROTOCOL": "file"})):

                # 1. Single plugin into rolling `plugins` Release
                run_stage("devicemanager", commit1, label="dm1")
                self.assertIn("plugins", releases)
                self.assertEqual(git_raw(remote, "tag", "-l", "plugin-*"), "")
                self.assertEqual(git_raw(remote, "rev-parse", "refs/tags/plugins^{commit}"), commit1)
                cat1 = json.loads(git_raw(remote, "show", "refs/heads/catalog:catalog.json"))
                self.assertEqual([(p["id"], p["releaseTag"]) for p in cat1["packages"]], [("devicemanager", "plugins")])
                self.assertIn(f"/tree/{commit1}/adapters/devicemanager", releases["plugins"]["body"])

                # 2. Batch `plugins-changed` publishes only the remaining 2 plugins (dockerctl + pcbackup)
                run_stage("plugins-changed", commit1, label="batch1")
                cat2 = json.loads(git_raw(remote, "show", "refs/heads/catalog:catalog.json"))
                self.assertEqual(sorted(p["id"] for p in cat2["packages"]), ["devicemanager", "dockerctl", "pcbackup"])
                self.assertIn("改进 Compose 提示", releases["plugins"]["body"])

                # 3. `plugins-changed` no-ops cleanly when nothing changed
                noop_stage = run_stage("plugins-changed", commit1, label="noop")
                self.assertEqual(json.loads((noop_stage / "plan.json").read_text())["plugins"], [])

                # 4. Two subsequent devicemanager bumps verify pruning keeps latest 2 versions and preserves commit links.
                spec_path = source / "adapters/devicemanager/spec.json"
                for next_ver in ("9.0.1", "9.0.2"):
                    spec = json.loads(spec_path.read_text(encoding="utf-8"))
                    spec["version"] = next_ver
                    spec_path.write_text(json.dumps(spec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                    git_raw(source, "add", str(spec_path))
                    git_raw(source, "commit", "-qm", f"bump dm {next_ver}")
                    git_raw(source, "push", "-q", "origin", "main")
                    new_commit = git_raw(source, "rev-parse", "HEAD")
                    run_stage("devicemanager", new_commit, label=next_ver)

                dm_assets = sorted(a["name"] for a in releases["plugins"]["assets"] if a["name"].startswith("devicemanager-"))
                self.assertEqual(dm_assets, ["devicemanager-9.0.1.mihub", "devicemanager-9.0.2.mihub"])
                self.assertTrue(any(name.startswith("devicemanager-") and name not in dm_assets for _, name in deleted_assets))
                # Prior sibling commit SHA link is preserved in Release body.
                self.assertIn(f"/tree/{commit1}/adapters/dockerctl", releases["plugins"]["body"])

                head_commit = git_raw(source, "rev-parse", "HEAD")
                # 5. Hub release publishes ONLY 2 assets (bootstrap + sig), pushing hub-release.json* to hub-stable.
                hub_ver = (source / "hub/VERSION").read_text(encoding="ascii").strip()
                hub_tag = f"v{hub_ver}"
                run_stage("hub", head_commit)
                self.assertEqual(
                    {a["name"] for a in releases[hub_tag]["assets"]},
                    {actions_release.ARCHIVE_NAME, actions_release.SIGNATURE_NAME},
                )
                stable_head = git_raw(remote, "rev-parse", "refs/heads/hub-stable")
                self.assertEqual(
                    set(git_raw(remote, "ls-tree", "--name-only", stable_head).splitlines()),
                    set(workflow.STABLE_FILES),
                )
                self.assertNotIn("SDK", releases[hub_tag]["body"])

                # 6. Standalone plugin-sdk release publishes ONLY 2 assets (.pyz + .pyz.sig).
                sdk_ver = (source / sdk.VERSION_PATH).read_text(encoding="ascii").strip()
                sdk_tag = f"sdk-v{sdk_ver}"
                run_stage("plugin-sdk", head_commit)
                self.assertEqual({a["name"] for a in releases[sdk_tag]["assets"]}, set(sdk.release_names(sdk_ver)))
                subprocess.run(
                    [sys.executable, str(work / "gh-releases" / sdk_tag / sdk.release_names(sdk_ver)[0]), "--help"],
                    check=True, cwd=work, stdout=subprocess.DEVNULL,
                )

                # 7. Windows companion release publishes ONLY 2 assets (zip + zip.sig); manifest stays in workflow stage.
                comp_tag = f"companion-v{actions_release.COMPANION_VERSION}"
                comp_stage = run_stage("windows-companion", head_commit)
                self.assertEqual(
                    {a["name"] for a in releases[comp_tag]["assets"]},
                    {actions_release.COMPANION_ZIP, actions_release.COMPANION_ZIP + ".sig"},
                )
                self.assertTrue((comp_stage / "companion-release.json").is_file())
                self.assertTrue(verify_companion_release(release_dir=comp_stage / "assets", public_key=public)["ok"])

    def test_release_info_embeds_per_component_release_notes_when_present(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp)
            (source / "hub").mkdir()
            (source / "hub/VERSION").write_text("1.6.1\n", encoding="ascii")
            (source / "plugin_sdk").mkdir()
            (source / "plugin_sdk/VERSION").write_text("1.6.0\n", encoding="ascii")
            (source / "plugin_sdk/MIN_HUB_VERSION").write_text("1.3.2\n", encoding="ascii")
            releases_dir = source / "docs/releases"
            releases_dir.mkdir(parents=True)
            (releases_dir / "v1.6.1.md").write_text("### Hub 更新\n\n- 精简附件\n", encoding="utf-8")
            (releases_dir / "sdk-v1.6.0.md").write_text("### SDK 更新\n\n- 独立发版\n", encoding="utf-8")

            hub_tag, hub_names, _, hub_notes = actions_release.release_info("hub", "abc1234", source=source)
            self.assertEqual(hub_tag, "v1.6.1")
            self.assertEqual(hub_names, ["xmhub-bootstrap.tar.gz", "xmhub-bootstrap.tar.gz.sig"])
            self.assertIn("### Hub 更新\n\n- 精简附件", hub_notes)

            sdk_tag, sdk_names, _, sdk_notes = actions_release.release_info("plugin-sdk", "abc1234", source=source)
            self.assertEqual(sdk_tag, "sdk-v1.6.0")
            self.assertEqual(sdk_names, ["xmhub-plugin-1.6.0.pyz", "xmhub-plugin-1.6.0.pyz.sig"])
            self.assertIn("### SDK 更新\n\n- 独立发版", sdk_notes)

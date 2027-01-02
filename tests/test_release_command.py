"""Exercise actions_release and download_plugin_sdk against an isolated Git remote."""

import argparse
import contextlib
import io
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from hub import signing
from hub.signing import SignatureError, ensure_signing_key, find_openssl, sha256_digest, sign_detached
from scripts import actions_release, build_plugin_sdk as sdk, download_plugin_sdk, publish_signed_release as workflow, verify_release
from scripts.build_pcbackup_companion import package_and_sign_companion_dir
from scripts.verify_pcbackup_companion import verify_companion_release
from scripts.verify_release import VerificationError
from tests._helpers import REPO_ROOT


class ReleaseCommandTest(unittest.TestCase):
    def test_sdk_openssl_fallback_rejects_unusable_or_untrusted_targets(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, PATH=""):
            work = Path(tmp)
            for candidates in ((), (str(work), str(work / "missing"))):
                with (self.subTest(candidates=candidates),
                      patch.object(download_plugin_sdk, "OPENSSL_CANDIDATES", candidates),
                      self.assertRaisesRegex(ValueError, "找不到 openssl")):
                    download_plugin_sdk._find_openssl()

            if os.name != "posix":
                return
            target = work / "tool"
            target.touch()
            link = work / "openssl"
            link.symlink_to(target)
            with patch.object(download_plugin_sdk, "OPENSSL_CANDIDATES", (str(link),)):
                # Group/other write should be rejected even when the file is executable.
                for mode in (0o644, 0o775, 0o757):
                    target.chmod(mode)
                    with self.subTest(mode=oct(mode)), self.assertRaisesRegex(ValueError, "找不到 openssl"):
                        download_plugin_sdk._find_openssl()
                target.chmod(0o755)
                selected = download_plugin_sdk._find_openssl()
                self.assertEqual(selected.checked_path(), str(target.resolve()))
                # An explicit PATH retains the user's chosen invocation name.
                with patch.dict(os.environ, PATH=str(work)):
                    self.assertEqual(download_plugin_sdk._find_openssl().checked_path(), str(link))
                target.chmod(0o775)
                with self.assertRaisesRegex(ValueError, "权限已变化"):
                    selected.checked_path()
                target.chmod(0o755)
                with patch.object(Path, "lstat") as stat_target, patch.object(os, "getuid", return_value=1000):
                    stat_target.return_value.st_mode = 0o100755
                    stat_target.return_value.st_uid = 0
                    self.assertEqual(download_plugin_sdk._find_openssl().checked_path(), str(target.resolve()))
                    stat_target.return_value.st_uid = 1001
                    with self.assertRaisesRegex(ValueError, "找不到 openssl"):
                        download_plugin_sdk._find_openssl()
                moved = target.rename(work / "moved")
                target.symlink_to(moved)
                with self.assertRaisesRegex(ValueError, "备用 OpenSSL"):
                    selected.checked_path()

    def test_signing_openssl_discovery_parity_with_sdk_downloader(self):
        self.assertEqual(signing.OPENSSL_CANDIDATES, download_plugin_sdk.OPENSSL_CANDIDATES)

        signing_src = (REPO_ROOT / "hub" / "signing.py").read_text(encoding="utf-8")
        downloader_src = (REPO_ROOT / "scripts" / "download_plugin_sdk.py").read_text(encoding="utf-8")
        signing_code = compile(signing_src, str(REPO_ROOT / "hub" / "signing.py"), "exec")
        downloader_code = compile(downloader_src, str(REPO_ROOT / "scripts" / "download_plugin_sdk.py"), "exec")

        candidates_by_platform = {}
        for os_name, platform in (("nt", "win32"), ("posix", "darwin"), ("posix", "linux")):
            with (self.subTest(os_name=os_name, platform=platform),
                  patch.object(os, "name", os_name),
                  patch.object(sys, "platform", platform)):
                signing_ns: dict[str, object] = {"__name__": "_parity_signing"}
                downloader_ns: dict[str, object] = {"__name__": "_parity_downloader"}
                exec(signing_code, signing_ns)
                exec(downloader_code, downloader_ns)
                self.assertEqual(signing_ns["OPENSSL_CANDIDATES"], downloader_ns["OPENSSL_CANDIDATES"])
                candidates_by_platform[platform] = signing_ns["OPENSSL_CANDIDATES"]

        win_candidates = candidates_by_platform["win32"]
        self.assertIn(r"C:\Program Files\Git\ucrt64\bin\openssl.exe", win_candidates)

        mac_candidates = candidates_by_platform["darwin"]
        self.assertLess(
            mac_candidates.index("/opt/homebrew/opt/openssl@3/bin/openssl"),
            mac_candidates.index("/usr/bin/openssl"),
        )

        # Verify fallback selection with synthetic platform paths and a pinned PATH lookup stub
        # so the test behaves identically on Windows, macOS, and Linux hosts.
        def synthetic_path_factory(pure_cls, existing):
            existing_paths = {pure_cls(item) for item in existing}

            class SyntheticPath:
                def __init__(self, raw):
                    self._pure = pure_cls(raw)

                def resolve(self, strict=False):
                    if self._pure in existing_paths:
                        return self
                    raise FileNotFoundError(str(self._pure))

                def __str__(self):
                    return str(self._pure)

            return SyntheticPath

        with patch.object(signing.shutil, "which", return_value=None) as which_mock:
            ucrt64 = PureWindowsPath(r"C:\Program Files\Git\ucrt64\bin\openssl.exe")
            with (patch.object(signing, "OPENSSL_CANDIDATES", win_candidates),
                  patch.object(signing, "Path", synthetic_path_factory(PureWindowsPath, (ucrt64,))),
                  patch.object(signing, "_fallback_identity", return_value=(1, 2))):
                self.assertEqual(signing.find_openssl(), str(ucrt64))

            homebrew = PurePosixPath("/opt/homebrew/opt/openssl@3/bin/openssl")
            system_ssl = PurePosixPath("/usr/bin/openssl")
            with (patch.object(signing, "OPENSSL_CANDIDATES", mac_candidates),
                  patch.object(signing, "Path", synthetic_path_factory(PurePosixPath, (homebrew, system_ssl))),
                  patch.object(signing, "_fallback_identity", return_value=(1, 3))):
                self.assertEqual(signing.find_openssl(), str(homebrew))

            self.assertEqual(which_mock.call_count, 2)

        # Verify identical acceptance/rejection rules between hub.signing and scripts/download_plugin_sdk.
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, PATH=""):
            work = Path(tmp)
            for candidates in ((), (str(work), str(work / "missing"))):
                with (self.subTest(candidates=candidates),
                      patch.object(signing, "OPENSSL_CANDIDATES", candidates),
                      patch.object(download_plugin_sdk, "OPENSSL_CANDIDATES", candidates)):
                    with self.assertRaisesRegex(SignatureError, r"installation location.*permissions.*PATH"):
                        signing.find_openssl()
                    with self.assertRaisesRegex(ValueError, "找不到 openssl"):
                        download_plugin_sdk._find_openssl()

            if os.name != "posix":
                return

            target = work / "tool"
            target.touch()
            link = work / "openssl"
            link.symlink_to(target)
            with (patch.object(signing, "OPENSSL_CANDIDATES", (str(link),)),
                  patch.object(download_plugin_sdk, "OPENSSL_CANDIDATES", (str(link),))):
                for mode in (0o644, 0o775, 0o757):
                    target.chmod(mode)
                    with self.subTest(mode=oct(mode)):
                        with self.assertRaisesRegex(SignatureError, r"installation location.*permissions.*PATH"):
                            signing.find_openssl()
                        with self.assertRaisesRegex(ValueError, "找不到 openssl"):
                            download_plugin_sdk._find_openssl()

                target.chmod(0o755)
                expected_resolved = str(target.resolve())
                self.assertEqual(signing.find_openssl(), expected_resolved)
                self.assertEqual(download_plugin_sdk._find_openssl().checked_path(), expected_resolved)

                with patch.dict(os.environ, PATH=str(work)):
                    self.assertEqual(signing.find_openssl(), str(link))
                    self.assertEqual(download_plugin_sdk._find_openssl().checked_path(), str(link))

                with patch.object(Path, "lstat") as stat_target, patch.object(os, "getuid", return_value=1000):
                    stat_target.return_value.st_mode = 0o100755
                    stat_target.return_value.st_uid = 0
                    self.assertEqual(signing.find_openssl(), expected_resolved)
                    self.assertEqual(download_plugin_sdk._find_openssl().checked_path(), expected_resolved)

                    stat_target.return_value.st_uid = 1001
                    with self.assertRaisesRegex(SignatureError, r"installation location.*permissions.*PATH"):
                        signing.find_openssl()
                    with self.assertRaisesRegex(ValueError, "找不到 openssl"):
                        download_plugin_sdk._find_openssl()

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
            openssl = Path(find_openssl()).absolute()
            if os.name == "posix":
                # Run in place so portable builds can find their $ORIGIN-relative libraries.
                launcher = work / "trusted-openssl"
                launcher.write_text(f'#!/bin/sh\nexec {shlex.quote(str(openssl))} "$@"\n', encoding="utf-8")
                launcher.chmod(0o700)
                openssl = launcher

            def download_without_openssl_on_path(version):
                # Exercise both the key fingerprint and real signature check via the fallback.
                with (patch.dict(os.environ, {"PATH": str(work / "empty-bin")}),
                      patch.object(download_plugin_sdk, "OPENSSL_CANDIDATES", (str(work), str(openssl)))):
                    return download_plugin_sdk.download_sdk(version, installed)

            with (patch.object(download_plugin_sdk, "RELEASES", releases.as_uri()),
                  patch.object(download_plugin_sdk, "PUBLIC_KEY_SHA256", pin)):
                rec = download_without_openssl_on_path(sdk_ver)
                self.assertEqual(rec["releaseTag"], f"sdk-v{sdk_ver}")
                self.assertEqual(rec["version"], sdk_ver)
                self.assertEqual(rec["sha256"], sha256_digest(archive))
                self.assertEqual(installed.read_bytes(), archive.read_bytes())
                # Tamper preserves previously installed SDK.
                valid_bytes = archive.read_bytes()
                installed.write_bytes(b"previous SDK")
                archive.write_bytes(b"modified archive")
                with self.assertRaises(subprocess.CalledProcessError):
                    download_without_openssl_on_path(sdk_ver)
                self.assertEqual(installed.read_bytes(), b"previous SDK")
                archive.write_bytes(valid_bytes)

                # 2. Legacy v1.3.2 fallback (3 files: .pyz + .json + .json.sig)
                legacy_ver = "1.3.2"
                legacy_rel = releases / f"v{legacy_ver}"
                legacy_rel.mkdir(parents=True)
                l_arch, l_meta, l_sig = (legacy_rel / name for name in sdk.legacy_release_names(legacy_ver))
                sdk.build(l_arch)
                # The digest in the signed manifest must cover the entire file, across reads.
                with zipfile.ZipFile(l_arch, "a") as bundle:
                    bundle.writestr("large-fixture", bytes(1024 * 1024))
                l_record = sdk.release_metadata(l_arch, legacy_ver, "a" * 40, legacy_ver)
                l_meta.write_text(json.dumps(l_record), encoding="utf-8")
                sign_detached(l_meta, private, l_sig)
                self.assertEqual(download_without_openssl_on_path(legacy_ver), l_record)
                self.assertEqual(installed.read_bytes(), l_arch.read_bytes())
                installed.write_bytes(b"previous SDK")

                if os.name == "posix":
                    fetch = download_plugin_sdk._fetch

                    def replace_after_fetch(tag, name, dest):
                        fetch(tag, name, dest)
                        if name == asset:
                            # Same owner, mode and contents, different file.
                            replacement = work / "replacement"
                            replacement.write_bytes(launcher.read_bytes())
                            replacement.chmod(0o700)
                            replacement.replace(launcher)

                    for version, asset in ((sdk_ver, "repository-public.pem"), (sdk_ver, archive.name),
                                           (legacy_ver, l_arch.name)):
                        with (self.subTest(replaced_after=asset),
                              patch.object(download_plugin_sdk, "_fetch", side_effect=replace_after_fetch),
                              self.assertRaisesRegex(ValueError, "备用 OpenSSL")):
                            download_without_openssl_on_path(version)
                        self.assertEqual(installed.read_bytes(), b"previous SDK")

                for field in ("sourceCommit", "minHubVersion", "file", "version", "sha256"):
                    incomplete = l_record.copy()
                    del incomplete[field]
                    l_meta.write_text(json.dumps(incomplete), encoding="utf-8")
                    sign_detached(l_meta, private, l_sig)
                    with self.subTest(missing=field), self.assertRaisesRegex(ValueError, "签名清单"):
                        download_without_openssl_on_path(legacy_ver)
                    self.assertEqual(installed.read_bytes(), b"previous SDK")

                # 3. Missing version error mentions both sdk-vX.Y.Z and legacy vX.Y.Z paths.
                with self.assertRaises(ValueError) as missing_ctx:
                    download_without_openssl_on_path("9.9.9")
                self.assertIn("sdk-v9.9.9", str(missing_ctx.exception))
                self.assertIn("v9.9.9", str(missing_ctx.exception))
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
            for name in ("LICENSE", "COPYING.md", ".gitattributes", sdk.PUBLISH_WORKFLOW):
                (source / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(REPO_ROOT / name, source / name)
            (source / "docs/releases").mkdir(parents=True)
            docker_version = json.loads((source / "adapters/dockerctl/spec.json").read_text(encoding="utf-8"))["version"]
            hub_version = (source / "hub/VERSION").read_text(encoding="ascii").strip()
            sdk_version = (source / sdk.VERSION_PATH).read_text(encoding="ascii").strip()
            (source / f"docs/releases/plugin-dockerctl-v{docker_version}.md").write_text("- 改进 Compose 提示\n", encoding="utf-8")
            (source / f"docs/releases/v{hub_version}.md").write_text("- Hub 精简发版\n", encoding="utf-8")
            (source / f"docs/releases/sdk-v{sdk_version}.md").write_text("- SDK 更新说明\n", encoding="utf-8")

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
            edit_calls: list[tuple[str, tuple]] = []
            upload_calls: list[tuple[str, list[str]]] = []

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
                        upload_calls.append((tag, [f.name for f in files]))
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
                        edit_calls.append((tag, args))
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
                          label: str = "", attest_checksums: Path | None = None):
                stage = work / f"stage-{target}-{label or commit[:7]}-{'r' if rehearsal else 'p'}"
                ns = argparse.Namespace(
                    target=target, output=stage, signing_key=private, rehearsal=rehearsal,
                    companion_zip=comp_zip if target == "windows-companion" else None,
                    rclone_bin=None, mibee_nvr_bin=None, attest_checksums=attest_checksums,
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
                  patch.dict(workflow.os.environ, {"GH_TOKEN": ""}),
                  patch.object(workflow.urllib.request, "urlopen", side_effect=public_url),
                  patch("scripts.build_bootstrap.REPO_ROOT", source),
                  patch("scripts.build_catalog.REPO_ROOT", source),
                  patch("scripts.build_catalog.ALL_PLUGIN_IDS", ["devicemanager", "dockerctl", "pcbackup"]),
                  patch.dict(os.environ, {"GIT_ALLOW_PROTOCOL": "file"})):

                # 1. Single plugin into rolling `plugins` Release
                attest_dm1 = work / "attest-dm1.sha256"
                stage_dm1 = run_stage("devicemanager", commit1, label="dm1", attest_checksums=attest_dm1)
                self.assertIn("plugins", releases)
                self.assertEqual(git_raw(remote, "tag", "-l", "plugin-*"), "")
                self.assertEqual(git_raw(remote, "rev-parse", "refs/tags/plugins^{commit}"), commit1)
                cat1 = json.loads(git_raw(remote, "show", "refs/heads/catalog:catalog.json"))
                self.assertEqual([(p["id"], p["releaseTag"]) for p in cat1["packages"]], [("devicemanager", "plugins")])
                self.assertIn(f"/tree/{commit1}/adapters/devicemanager", releases["plugins"]["body"])
                dm1_asset = cat1["packages"][0]["assetName"]
                self.assertEqual(
                    attest_dm1.read_text(encoding="utf-8"),
                    f"{sha256_digest(stage_dm1 / 'assets' / dm1_asset)}  {dm1_asset}\n",
                )

                # Reject attest_checksums path placed inside staged output directory.
                bad_stage = work / "stage-bad-attest"
                bad_stage.mkdir()
                with self.assertRaisesRegex(ValueError, "outside the staged output directory"):
                    actions_release._write_attest_checksums(bad_stage / "attest.sha256", bad_stage, [], rehearsal=False)

                # 2. Batch `plugins-changed` publishes only the remaining 2 plugins (dockerctl + pcbackup)
                attest_batch1 = work / "attest-batch1.sha256"
                stage_batch1 = run_stage("plugins-changed", commit1, label="batch1", attest_checksums=attest_batch1)
                cat2 = json.loads(git_raw(remote, "show", "refs/heads/catalog:catalog.json"))
                self.assertEqual(sorted(p["id"] for p in cat2["packages"]), ["devicemanager", "dockerctl", "pcbackup"])
                self.assertIn("改进 Compose 提示", releases["plugins"]["body"])
                batch1_assets = sorted(p["assetName"] for p in cat2["packages"] if p["id"] in {"dockerctl", "pcbackup"})
                self.assertEqual(
                    attest_batch1.read_text(encoding="utf-8"),
                    "".join(f"{sha256_digest(stage_batch1 / 'assets' / name)}  {name}\n" for name in batch1_assets),
                )

                # 3. `plugins-changed` no-ops cleanly when nothing changed
                attest_noop = work / "attest-noop.sha256"
                attest_noop.write_text("stale\n", encoding="utf-8")
                noop_stage = run_stage("plugins-changed", commit1, label="noop", attest_checksums=attest_noop)
                self.assertEqual(json.loads((noop_stage / "plan.json").read_text())["plugins"], [])
                self.assertFalse(attest_noop.exists())

                # 4. Two subsequent devicemanager bumps verify pruning keeps latest 2 versions and preserves commit links.
                spec_path = source / "adapters/devicemanager/spec.json"
                for next_ver in ("9.0.1", "9.0.2"):
                    spec = json.loads(spec_path.read_text(encoding="utf-8"))
                    spec["version"] = next_ver
                    spec_path.write_text(json.dumps(spec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                    git_raw(source, "add", str(spec_path))
                    if next_ver == "9.0.2":
                        dm_notes = source / "docs/releases/plugin-devicemanager-v9.0.2.md"
                        dm_notes.write_text("- 改进设备管理状态提示\n", encoding="utf-8")
                        git_raw(source, "add", str(dm_notes))
                    git_raw(source, "commit", "-qm", f"bump dm {next_ver}")
                    git_raw(source, "push", "-q", "origin", "main")
                    new_commit = git_raw(source, "rev-parse", "HEAD")
                    run_stage("devicemanager", new_commit, label=next_ver)

                dm_assets = sorted(a["name"] for a in releases["plugins"]["assets"] if a["name"].startswith("devicemanager-"))
                self.assertEqual(dm_assets, ["devicemanager-9.0.1.mihub", "devicemanager-9.0.2.mihub"])
                self.assertTrue(any(name.startswith("devicemanager-") and name not in dm_assets for _, name in deleted_assets))
                # Prior sibling commit SHA link is preserved in Release body.
                self.assertIn(f"/tree/{commit1}/adapters/dockerctl", releases["plugins"]["body"])

                # 4b. Policy-only update on a plugin already on rolling `plugins` Release updates catalog without rebuilding
                #     and preserves existing `### 本次更新说明` without editing the `plugins` Release body.
                body_before_policy = releases["plugins"]["body"]
                self.assertIn("### 本次更新说明", body_before_policy)
                self.assertIn("改进设备管理状态提示", body_before_policy)
                edits_before_policy = len(edit_calls)
                dm_spec_data = json.loads(spec_path.read_text(encoding="utf-8"))
                dm_spec_data["autoUpdate"] = False
                dm_spec_data["suppressUpdate"] = True
                spec_path.write_text(json.dumps(dm_spec_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                git_raw(source, "add", str(spec_path))
                git_raw(source, "commit", "-qm", "suppress dm 9.0.2")
                git_raw(source, "push", "-q", "origin", "main")
                policy_commit = git_raw(source, "rev-parse", "HEAD")
                attest_dm_policy = work / "attest-dm-policy.sha256"
                with patch.object(actions_release, "build_plugin_release", side_effect=AssertionError("must not rebuild")):
                    dm_policy_stage = run_stage("plugins-changed", policy_commit, label="dm-policy",
                                                attest_checksums=attest_dm_policy)
                self.assertFalse(attest_dm_policy.exists())
                cat_pol = json.loads(git_raw(remote, "show", "refs/heads/catalog:catalog.json"))
                dm_pol_entry = next(p for p in cat_pol["packages"] if p["id"] == "devicemanager")
                self.assertIs(dm_pol_entry["autoUpdate"], False)
                self.assertIs(dm_pol_entry["suppressUpdate"], True)
                self.assertEqual(dm_pol_entry["releaseTag"], "plugins")
                self.assertFalse(any(t == "plugins" for t, _ in edit_calls[edits_before_policy:]))
                self.assertEqual(releases["plugins"]["body"], body_before_policy)
                # Policy-only update keeps the plugin's original build commit SHA link.
                self.assertIn(f"/tree/{new_commit}/adapters/devicemanager", releases["plugins"]["body"])
                self.assertNotIn(f"/tree/{policy_commit}/adapters/devicemanager", releases["plugins"]["body"])

                # 4b-retry. `already_published` retry after catalog advanced still verifies staged .mihub bytes and signature.
                tampered_stage = work / "tampered-dm-policy-stage"
                shutil.copytree(dm_policy_stage, tampered_stage)
                (tampered_stage / "assets" / "devicemanager-9.0.2.mihub").write_bytes(b"tampered mihub bytes")
                saved_assets = list(releases["plugins"]["assets"])
                uploads_before_tamper = len(upload_calls)
                try:
                    releases["plugins"]["assets"] = [
                        a for a in saved_assets if a["name"] != "devicemanager-9.0.2.mihub"
                    ]
                    with tempfile.TemporaryDirectory(dir=work) as p_tmp, self.assertRaises((ValueError, SignatureError, zipfile.BadZipFile)):
                        actions_release.publish("plugins-changed", policy_commit, tampered_stage, Path(p_tmp))
                finally:
                    releases["plugins"]["assets"] = saved_assets
                self.assertEqual(len(upload_calls), uploads_before_tamper)

                # 4c. Legacy-tag policy-only update (alone and mixed with rolling bump) keeps legacy releaseTag
                #     and does NOT upload the legacy .mihub onto the rolling `plugins` Release.
                legacy_ver = "2.0.0"
                legacy_tag = f"plugin-dockerctl-v{legacy_ver}"
                dk_spec_path = source / "adapters/dockerctl/spec.json"
                dk_spec = json.loads(dk_spec_path.read_text(encoding="utf-8"))
                dk_spec["version"] = legacy_ver
                dk_spec_path.write_text(json.dumps(dk_spec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                git_raw(source, "add", str(dk_spec_path))
                git_raw(source, "commit", "-qm", "legacy dockerctl")
                git_raw(source, "push", "-q", "origin", "main")
                legacy_commit = git_raw(source, "rev-parse", "HEAD")
                legacy_built = work / "legacy-dk-build"
                legacy_entry = actions_release.build_plugin_release("dockerctl", legacy_tag, private, legacy_built)
                legacy_asset = legacy_built / legacy_entry["assetName"]
                legacy_rdir = _record_dir(legacy_tag)
                shutil.copyfile(legacy_asset, legacy_rdir / legacy_asset.name)
                releases[legacy_tag] = {
                    "tagName": legacy_tag, "targetCommitish": legacy_commit, "isDraft": False, "body": "",
                    "assets": [{"name": legacy_asset.name, "state": "uploaded",
                                "digest": "sha256:" + sha256_digest(legacy_asset)}],
                }
                # Point catalog's dockerctl entry at the legacy tag.
                cur_cat_head = git_raw(remote, "rev-parse", "refs/heads/catalog")
                cur_cat_dir = work / "cur-cat-legacy"
                with tempfile.TemporaryDirectory(dir=work) as exp_tmp:
                    workflow.export_index(cur_cat_head, cur_cat_dir, cwd=source)
                leg_cand_dir = work / "leg-cand"
                actions_release.make_batch_candidate(
                    current=cur_cat_dir, items=[(legacy_entry, legacy_asset)],
                    tag={"dockerctl": legacy_tag}, public_key=public, signing_key=private, output=leg_cand_dir,
                )
                workflow.promote_catalog(leg_cand_dir, cur_cat_head, public, "Seed legacy dockerctl", repo_dir=source)
                # Flip policy on legacy dockerctl without version bump.
                dk_spec["suppressUpdate"] = True
                dk_spec_path.write_text(json.dumps(dk_spec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                git_raw(source, "add", str(dk_spec_path))
                git_raw(source, "commit", "-qm", "suppress legacy dockerctl")
                git_raw(source, "push", "-q", "origin", "main")
                leg_pol_commit = git_raw(source, "rev-parse", "HEAD")
                attest_dk_policy = work / "attest-dk-policy.sha256"
                with patch.object(actions_release, "build_plugin_release", side_effect=AssertionError("must not rebuild")):
                    run_stage("plugins-changed", leg_pol_commit, label="dk-legacy-policy",
                              attest_checksums=attest_dk_policy)
                self.assertFalse(attest_dk_policy.exists())
                cat_leg = json.loads(git_raw(remote, "show", "refs/heads/catalog:catalog.json"))
                dk_leg_entry = next(p for p in cat_leg["packages"] if p["id"] == "dockerctl")
                self.assertEqual(dk_leg_entry["releaseTag"], legacy_tag)
                self.assertIs(dk_leg_entry["suppressUpdate"], True)
                self.assertNotIn(legacy_asset.name, {a["name"] for a in releases["plugins"]["assets"]})

                # Also verify mixed batch: rolling bump (pcbackup) + legacy policy change (dockerctl).
                dk_spec["autoUpdate"] = False
                dk_spec_path.write_text(json.dumps(dk_spec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                pcb_spec_path = source / "adapters/pcbackup/spec.json"
                pcb_spec = json.loads(pcb_spec_path.read_text(encoding="utf-8"))
                pcb_spec["version"] = "9.1.0"
                pcb_spec_path.write_text(json.dumps(pcb_spec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                git_raw(source, "add", str(dk_spec_path), str(pcb_spec_path))
                git_raw(source, "commit", "-qm", "mixed rolling and legacy policy")
                git_raw(source, "push", "-q", "origin", "main")
                mixed_commit = git_raw(source, "rev-parse", "HEAD")
                attest_mixed = work / "attest-mixed.sha256"
                mixed_stage = run_stage("plugins-changed", mixed_commit, label="mixed-batch",
                                        attest_checksums=attest_mixed)
                self.assertEqual(
                    attest_mixed.read_text(encoding="utf-8"),
                    f"{sha256_digest(mixed_stage / 'assets' / 'pcbackup-9.1.0.mihub')}  pcbackup-9.1.0.mihub\n",
                )
                cat_mixed = json.loads(git_raw(remote, "show", "refs/heads/catalog:catalog.json"))
                mixed_by_id = {p["id"]: p for p in cat_mixed["packages"]}
                self.assertEqual(mixed_by_id["pcbackup"]["version"], "9.1.0")
                self.assertEqual(mixed_by_id["pcbackup"]["releaseTag"], "plugins")
                self.assertEqual(mixed_by_id["dockerctl"]["releaseTag"], legacy_tag)
                self.assertIs(mixed_by_id["dockerctl"]["autoUpdate"], False)
                self.assertNotIn(legacy_asset.name, {a["name"] for a in releases["plugins"]["assets"]})

                head_commit = git_raw(source, "rev-parse", "HEAD")
                # 5. Hub release publishes ONLY 2 assets (bootstrap + sig), pushing hub-release.json* to hub-stable.
                hub_ver = (source / "hub/VERSION").read_text(encoding="ascii").strip()
                hub_tag = f"v{hub_ver}"
                attest_hub = work / "attest-hub.sha256"
                hub_stage = run_stage("hub", head_commit, attest_checksums=attest_hub)
                self.assertEqual(
                    attest_hub.read_text(encoding="utf-8"),
                    f"{sha256_digest(hub_stage / 'assets' / actions_release.ARCHIVE_NAME)}  {actions_release.ARCHIVE_NAME}\n",
                )
                self.assertEqual(
                    {a["name"] for a in releases[hub_tag]["assets"]},
                    {actions_release.ARCHIVE_NAME, actions_release.SIGNATURE_NAME},
                )
                stable_head = git_raw(remote, "rev-parse", "refs/heads/hub-stable")
                self.assertEqual(
                    set(git_raw(remote, "ls-tree", "--name-only", stable_head).splitlines()),
                    set(workflow.STABLE_FILES),
                )
                # Auto-generated installation instructions must not advertise SDK
                # attachments here; release notes may mention the independent SDK.
                self.assertNotIn("SDK", releases[hub_tag]["body"].split("\n\n", 1)[0])

                # 6. Standalone plugin-sdk release publishes ONLY 2 assets (.pyz + .pyz.sig).
                sdk_ver = (source / sdk.VERSION_PATH).read_text(encoding="ascii").strip()
                sdk_tag = f"sdk-v{sdk_ver}"
                attest_sdk = work / "attest-sdk.sha256"
                sdk_stage = run_stage("plugin-sdk", head_commit, attest_checksums=attest_sdk)
                sdk_arch = sdk.release_names(sdk_ver)[0]
                self.assertEqual(
                    attest_sdk.read_text(encoding="utf-8"),
                    f"{sha256_digest(sdk_stage / 'assets' / sdk_arch)}  {sdk_arch}\n",
                )
                self.assertEqual({a["name"] for a in releases[sdk_tag]["assets"]}, set(sdk.release_names(sdk_ver)))
                subprocess.run(
                    [sys.executable, str(work / "gh-releases" / sdk_tag / sdk_arch), "--help"],
                    check=True, cwd=work, stdout=subprocess.DEVNULL,
                )
                # Resolve the actual caller generated by the released zipapp against
                # the remote tag, not the branch that happens to be checked out.
                released = work / "gh-releases" / sdk_tag / sdk_arch
                for template in ("static", "wsgi"):
                    project = work / f"example-{template}"
                    subprocess.run(
                        [sys.executable, "-I", str(released), "init", str(project), "--template", template,
                         "--id", "formats", "--plugin-id", "59014", "--port", "19884", "--author", "Example",
                         "--source", "https://github.com/example/formats"],
                        check=True, cwd=work, capture_output=True,
                    )
                    caller = (project / ".github/workflows/release.yml").read_text(encoding="utf-8")
                    uses, = [line.split("uses: ")[1] for line in caller.splitlines() if "uses: " in line]
                    path, ref = uses.split("@")
                    self.assertEqual(ref, sdk_tag)
                    self.assertEqual(path, f"{actions_release.REPOSITORY}/{sdk.PUBLISH_WORKFLOW}")
                    self.assertIn(f"sdk_version: '{sdk_ver}'", caller)
                    self.assertIn("PLUGIN_SOURCE_SIGNING_KEY: ${{ secrets.PLUGIN_SOURCE_SIGNING_KEY }}", caller)
                    self.assertNotIn("secrets: inherit", caller)
                    called = git_raw(remote, "show", f"refs/tags/{ref}:{path.split('/', 2)[2]}")
                    self.assertIn("workflow_call:", called)
                    self.assertIn("sdk_version:", called)
                    self.assertIn("PLUGIN_SOURCE_SIGNING_KEY:", called)

                # Rehearsal never emits build provenance checksums and clears any stale file.
                attest_rehearsal = work / "attest-rehearsal.sha256"
                attest_rehearsal.write_text("stale\n", encoding="utf-8")
                run_stage("plugin-sdk", head_commit, rehearsal=True, label="sdk-reh", attest_checksums=attest_rehearsal)
                self.assertFalse(attest_rehearsal.exists())

                # 7. Windows companion release publishes ONLY 2 assets (zip + zip.sig); manifest stays in workflow stage.
                #    Its provenance attestation is emitted from the protected `sign` job after verification.
                comp_tag = f"companion-v{actions_release.COMPANION_VERSION}"
                attest_comp = work / "attest-comp.sha256"
                comp_stage = run_stage("windows-companion", head_commit, attest_checksums=attest_comp)
                self.assertEqual(
                    attest_comp.read_text(encoding="utf-8"),
                    f"{sha256_digest(comp_stage / 'assets' / actions_release.COMPANION_ZIP)}  {actions_release.COMPANION_ZIP}\n",
                )
                self.assertEqual(
                    {a["name"] for a in releases[comp_tag]["assets"]},
                    {actions_release.COMPANION_ZIP, actions_release.COMPANION_ZIP + ".sig"},
                )
                self.assertTrue((comp_stage / "companion-release.json").is_file())
                self.assertTrue(verify_companion_release(release_dir=comp_stage / "assets", public_key=public)["ok"])

                # Windows companion rehearsal clears stale checksums and does not attest.
                attest_comp_reh = work / "attest-comp-reh.sha256"
                attest_comp_reh.write_text("stale\n", encoding="utf-8")
                run_stage("windows-companion", head_commit, rehearsal=True, label="comp-reh",
                          attest_checksums=attest_comp_reh)
                self.assertFalse(attest_comp_reh.exists())

                # Windows companion already-published reuse clears stale checksums and does not re-attest.
                attest_comp_reuse = work / "attest-comp-reuse.sha256"
                attest_comp_reuse.write_text("stale\n", encoding="utf-8")
                run_stage("windows-companion", head_commit, label="comp-reuse", attest_checksums=attest_comp_reuse)
                self.assertFalse(attest_comp_reuse.exists())

    def test_partial_sdk_and_companion_draft_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            source, remote = work / "src", work / "remote.git"
            source.mkdir()
            for directory in ("scripts", "hub", "plugin_sdk", "companion"):
                shutil.copytree(REPO_ROOT / directory, source / directory,
                                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            for name in ("LICENSE", "COPYING.md", ".gitattributes", sdk.PUBLISH_WORKFLOW):
                (source / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(REPO_ROOT / name, source / name)
            sdk_version = (source / sdk.VERSION_PATH).read_text(encoding="ascii").strip()
            (source / "docs/releases").mkdir(parents=True, exist_ok=True)
            (source / f"docs/releases/sdk-v{sdk_version}.md").write_text("- SDK 草稿恢复说明\n", encoding="utf-8")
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
            commit = git_raw(source, "rev-parse", "HEAD")

            drafts: dict[str, dict] = {}

            def _dir(tag: str) -> Path:
                d = work / "gh" / tag
                d.mkdir(parents=True, exist_ok=True)
                return d

            def fake_output(*args, cwd=source, stdin=None):
                if args[0] == "git":
                    return git_raw(cwd, *args[1:])
                if args[0] == "gh" and args[1] == "release":
                    verb, tag = args[2], args[3]
                    rdir = _dir(tag)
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
                    if verb == "upload":
                        for f in (a for a in args if isinstance(a, Path)):
                            shutil.copyfile(f, rdir / f.name)
                            drafts[tag]["assets"].append({
                                "name": f.name, "state": "uploaded", "digest": "sha256:" + sha256_digest(f),
                            })
                        return ""
                    if verb == "edit":
                        drafts[tag]["isDraft"] = False
                        return ""
                raise AssertionError(f"Unexpected output call: {args}")

            def fake_existing(tag: str):
                return json.loads(json.dumps(drafts[tag])) if tag in drafts else None

            def public_url(url: str, **_):
                tag, name = url.rsplit("/", 2)[1:]
                return (_dir(tag) / name).open("rb")

            # Prepare SDK archive + sig
            sdk_ver = (source / sdk.VERSION_PATH).read_text(encoding="ascii").strip()
            sdk_tag = f"sdk-v{sdk_ver}"
            sdk_arch_name, sdk_sig_name = sdk.release_names(sdk_ver)
            orig_sdk = work / "orig-sdk"
            orig_sdk.mkdir()
            sdk.build_release(orig_sdk, source, sdk_ver, commit, private)

            # Prepare Companion ZIP + sig
            onedir = work / "onedir" / "xiaomi-pcbackup-companion"
            (onedir / "_internal").mkdir(parents=True)
            (onedir / "_internal" / "meta.json").write_text("{}", encoding="utf-8")
            (onedir / "xiaomi-pcbackup-companion.exe").write_bytes(b"MZ-g")
            (onedir / "xiaomi-pcbackup-cli.exe").write_bytes(b"MZ-c")
            orig_comp = work / "orig-comp"
            comp_doc = package_and_sign_companion_dir(
                onedir_path=onedir, output_dir=orig_comp, signing_key=private,
                version=actions_release.COMPANION_VERSION, signing_mode="release-key",
            )
            comp_zip = orig_comp / comp_doc["artifact"]["filename"]
            comp_tag = f"companion-v{actions_release.COMPANION_VERSION}"
            comp_zip_name, comp_sig_name = actions_release.COMPANION_ZIP, actions_release.COMPANION_ZIP + ".sig"

            with (contextlib.chdir(source),
                  patch.object(actions_release, "ROOT", source),
                  patch.object(actions_release, "OFFICIAL", public),
                  patch.object(actions_release, "output", side_effect=fake_output),
                  patch.object(actions_release, "existing_release", side_effect=fake_existing),
                  patch.dict(workflow.os.environ, {"GH_TOKEN": ""}),
                  patch.object(workflow.urllib.request, "urlopen", side_effect=public_url),
                  patch.dict(os.environ, {"GIT_ALLOW_PROTOCOL": "file"})):

                # SDK archive-only draft matching commit build -> signs and uploads missing sig.
                rdir = _dir(sdk_tag)
                shutil.copyfile(orig_sdk / sdk_arch_name, rdir / sdk_arch_name)
                drafts[sdk_tag] = {
                    "tagName": sdk_tag, "targetCommitish": commit, "isDraft": True, "body": "",
                    "assets": [{"name": sdk_arch_name, "state": "uploaded",
                                "digest": "sha256:" + sha256_digest(orig_sdk / sdk_arch_name)}],
                }
                st = work / "st-sdk-arch"
                ns = argparse.Namespace(target="plugin-sdk", output=st, signing_key=private,
                                        rehearsal=False, companion_zip=None, rclone_bin=None, mibee_nvr_bin=None)
                with tempfile.TemporaryDirectory(dir=work) as s_tmp, tempfile.TemporaryDirectory(dir=work) as p_tmp:
                    actions_release.assemble(ns, commit, Path(s_tmp))
                    actions_release.publish("plugin-sdk", commit, st, Path(p_tmp))
                self.assertFalse(drafts[sdk_tag]["isDraft"])
                self.assertEqual({a["name"] for a in drafts[sdk_tag]["assets"]}, {sdk_arch_name, sdk_sig_name})

                # Complete SDK draft reuse must not emit new build provenance checksums.
                shutil.copyfile(orig_sdk / sdk_arch_name, rdir / sdk_arch_name)
                shutil.copyfile(orig_sdk / sdk_sig_name, rdir / sdk_sig_name)
                drafts[sdk_tag] = {
                    "tagName": sdk_tag, "targetCommitish": commit, "isDraft": True, "body": "",
                    "assets": [
                        {"name": sdk_arch_name, "state": "uploaded",
                         "digest": "sha256:" + sha256_digest(orig_sdk / sdk_arch_name)},
                        {"name": sdk_sig_name, "state": "uploaded",
                         "digest": "sha256:" + sha256_digest(orig_sdk / sdk_sig_name)},
                    ],
                }
                attest_full_draft = work / "attest-sdk-full-draft.sha256"
                st_full = work / "st-sdk-full-draft"
                ns_full = argparse.Namespace(target="plugin-sdk", output=st_full, signing_key=private,
                                             rehearsal=False, companion_zip=None, rclone_bin=None, mibee_nvr_bin=None,
                                             attest_checksums=attest_full_draft)
                with tempfile.TemporaryDirectory(dir=work) as s_tmp:
                    actions_release.assemble(ns_full, commit, Path(s_tmp))
                self.assertFalse(attest_full_draft.exists())
                self.assertEqual((st_full / "assets" / sdk_sig_name).read_bytes(), (orig_sdk / sdk_sig_name).read_bytes())

                # A valid signature alone cannot bind a complete draft to this commit.
                with zipfile.ZipFile(rdir / sdk_arch_name, "a") as other:
                    other.writestr("different-source.txt", b"different source")
                sign_detached(rdir / sdk_arch_name, private, rdir / sdk_sig_name)
                ns_full.output = work / "st-sdk-full-other"
                with tempfile.TemporaryDirectory(dir=work) as s_tmp, self.assertRaisesRegex(ValueError, "differs from commit"):
                    actions_release.assemble(ns_full, commit, Path(s_tmp))
                self.assertEqual(list((ns_full.output / "assets").iterdir()), [])

                # SDK tampered archive-only draft -> must fail closed without signing.
                (rdir / sdk_sig_name).unlink()
                with zipfile.ZipFile(rdir / sdk_arch_name, "w") as tampered_pyz:
                    tampered_pyz.writestr(sdk.VERSION_PATH, f"{sdk_ver}\n")
                    tampered_pyz.writestr(sdk.MIN_HUB_PATH, (source / sdk.MIN_HUB_PATH).read_text(encoding="ascii"))
                    tampered_pyz.writestr("__main__.py", "print('tampered')\n")
                drafts[sdk_tag] = {
                    "tagName": sdk_tag, "targetCommitish": commit, "isDraft": True, "body": "",
                    "assets": [{"name": sdk_arch_name, "state": "uploaded",
                                "digest": "sha256:" + sha256_digest(rdir / sdk_arch_name)}],
                }
                st_sdk_tampered = work / "st-sdk-tampered"
                ns_sdk_tampered = argparse.Namespace(target="plugin-sdk", output=st_sdk_tampered, signing_key=private,
                                                     rehearsal=False, companion_zip=None, rclone_bin=None, mibee_nvr_bin=None)
                with (tempfile.TemporaryDirectory(dir=work) as s_tmp,
                      patch.object(signing, "sign_detached", side_effect=AssertionError("must not sign tampered draft")),
                      self.assertRaisesRegex(ValueError, "differs from commit build")):
                    actions_release.assemble(ns_sdk_tampered, commit, Path(s_tmp))
                self.assertFalse((st_sdk_tampered / "assets" / sdk_sig_name).exists())

                # SDK sig-only draft with matching sig succeeds; mismatched sig fails closed.
                (rdir / sdk_arch_name).unlink()
                shutil.copyfile(orig_sdk / sdk_sig_name, rdir / sdk_sig_name)
                drafts[sdk_tag] = {
                    "tagName": sdk_tag, "targetCommitish": commit, "isDraft": True, "body": "",
                    "assets": [{"name": sdk_sig_name, "state": "uploaded",
                                "digest": "sha256:" + sha256_digest(orig_sdk / sdk_sig_name)}],
                }
                st2 = work / "st-sdk-sig"
                ns2 = argparse.Namespace(target="plugin-sdk", output=st2, signing_key=private,
                                         rehearsal=False, companion_zip=None, rclone_bin=None, mibee_nvr_bin=None)
                with tempfile.TemporaryDirectory(dir=work) as s_tmp, tempfile.TemporaryDirectory(dir=work) as p_tmp:
                    actions_release.assemble(ns2, commit, Path(s_tmp))
                    actions_release.publish("plugin-sdk", commit, st2, Path(p_tmp))
                self.assertEqual({a["name"] for a in drafts[sdk_tag]["assets"]}, {sdk_arch_name, sdk_sig_name})

                (rdir / sdk_arch_name).unlink()
                (rdir / sdk_sig_name).write_bytes(b"corrupted-sig")
                drafts[sdk_tag] = {
                    "tagName": sdk_tag, "targetCommitish": commit, "isDraft": True, "body": "",
                    "assets": [{"name": sdk_sig_name, "state": "uploaded",
                                "digest": "sha256:" + sha256_digest(rdir / sdk_sig_name)}],
                }
                st_bad = work / "st-sdk-bad"
                ns_bad = argparse.Namespace(target="plugin-sdk", output=st_bad, signing_key=private,
                                            rehearsal=False, companion_zip=None, rclone_bin=None, mibee_nvr_bin=None)
                with tempfile.TemporaryDirectory(dir=work) as s_tmp, self.assertRaises(SignatureError):
                    actions_release.assemble(ns_bad, commit, Path(s_tmp))

                # Companion unsigned ZIP-only draft -> must fail closed without signing (with or without --companion-zip).
                cdir = _dir(comp_tag)
                shutil.copyfile(comp_zip, cdir / comp_zip_name)
                drafts[comp_tag] = {
                    "tagName": comp_tag, "targetCommitish": commit, "isDraft": True, "body": "",
                    "assets": [{"name": comp_zip_name, "state": "uploaded",
                                "digest": "sha256:" + sha256_digest(comp_zip)}],
                }
                for suffix, supplied_zip in (("none", None), ("provided", comp_zip)):
                    cst_unsigned = work / f"st-comp-unsigned-{suffix}"
                    attest_unsigned = work / f"attest-comp-unsigned-{suffix}.sha256"
                    cns_unsigned = argparse.Namespace(target="windows-companion", output=cst_unsigned, signing_key=private,
                                                      rehearsal=False, companion_zip=supplied_zip, rclone_bin=None,
                                                      mibee_nvr_bin=None, attest_checksums=attest_unsigned)
                    with (tempfile.TemporaryDirectory(dir=work) as s_tmp,
                          patch.object(actions_release, "sign_companion_zip", side_effect=AssertionError("must not sign draft zip")),
                          self.assertRaisesRegex(ValueError, "unsigned")):
                        actions_release.assemble(cns_unsigned, commit, Path(s_tmp))
                    self.assertFalse((cst_unsigned / "assets" / comp_sig_name).exists())
                    self.assertFalse(attest_unsigned.exists())

                # Companion sig-only draft with matching sig succeeds and preserves the draft signature bytes.
                (cdir / comp_zip_name).unlink()
                shutil.copyfile(orig_comp / comp_sig_name, cdir / comp_sig_name)
                drafts[comp_tag] = {
                    "tagName": comp_tag, "targetCommitish": commit, "isDraft": True, "body": "",
                    "assets": [{"name": comp_sig_name, "state": "uploaded",
                                "digest": "sha256:" + sha256_digest(orig_comp / comp_sig_name)}],
                }
                cst2 = work / "st-comp-sig"
                cns2 = argparse.Namespace(target="windows-companion", output=cst2, signing_key=private,
                                          rehearsal=False, companion_zip=comp_zip, rclone_bin=None, mibee_nvr_bin=None)
                with tempfile.TemporaryDirectory(dir=work) as s_tmp, tempfile.TemporaryDirectory(dir=work) as p_tmp:
                    actions_release.assemble(cns2, commit, Path(s_tmp))
                    self.assertEqual((cst2 / "assets" / comp_sig_name).read_bytes(), (orig_comp / comp_sig_name).read_bytes())
                    actions_release.publish("windows-companion", commit, cst2, Path(p_tmp))
                self.assertEqual({a["name"] for a in drafts[comp_tag]["assets"]}, {comp_zip_name, comp_sig_name})

                # Companion sig-only draft with corrupted sig fails closed before calling sign_companion_zip.
                (cdir / comp_sig_name).write_bytes(b"corrupted-sig")
                drafts[comp_tag] = {
                    "tagName": comp_tag, "targetCommitish": commit, "isDraft": True, "body": "",
                    "assets": [{"name": comp_sig_name, "state": "uploaded",
                                "digest": "sha256:" + sha256_digest(cdir / comp_sig_name)}],
                }
                cst_bad = work / "st-comp-bad"
                cns_bad = argparse.Namespace(target="windows-companion", output=cst_bad, signing_key=private,
                                             rehearsal=False, companion_zip=comp_zip, rclone_bin=None, mibee_nvr_bin=None)
                with (tempfile.TemporaryDirectory(dir=work) as s_tmp,
                      patch.object(actions_release, "sign_companion_zip", side_effect=AssertionError("must not sign unverified draft")),
                      self.assertRaises(Exception)):
                    actions_release.assemble(cns_bad, commit, Path(s_tmp))

                # Hub complete draft with tampered bootstrap must fail verify_bootstrap BEFORE prepare_stable_files.
                hub_ver = (source / "hub/VERSION").read_text(encoding="ascii").strip()
                hub_tag = f"v{hub_ver}"
                hdir = _dir(hub_tag)
                (hdir / actions_release.ARCHIVE_NAME).write_bytes(b"tampered hub bootstrap")
                (hdir / actions_release.SIGNATURE_NAME).write_bytes(b"invalid sig")
                drafts[hub_tag] = {
                    "tagName": hub_tag, "targetCommitish": commit, "isDraft": True, "body": "",
                    "assets": [
                        {"name": actions_release.ARCHIVE_NAME, "state": "uploaded",
                         "digest": "sha256:" + sha256_digest(hdir / actions_release.ARCHIVE_NAME)},
                        {"name": actions_release.SIGNATURE_NAME, "state": "uploaded",
                         "digest": "sha256:" + sha256_digest(hdir / actions_release.SIGNATURE_NAME)},
                    ],
                }
                hst_bad = work / "st-hub-tampered"
                hns_bad = argparse.Namespace(target="hub", output=hst_bad, signing_key=private,
                                             rehearsal=False, companion_zip=None, rclone_bin=None, mibee_nvr_bin=None)
                with (tempfile.TemporaryDirectory(dir=work) as s_tmp,
                      patch.object(workflow, "prepare_stable_files", side_effect=AssertionError("must not sign unverified bootstrap")),
                      self.assertRaises(SignatureError)):
                    actions_release.assemble(hns_bad, commit, Path(s_tmp))

    def test_required_go_version_only_checks_plugins_needing_build(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp)
            for pid, ver in (("pcbackup", "1.0.0"), ("nvr", "1.0.0"), ("songloft", "1.0.0")):
                pdir = source / "adapters" / pid
                pdir.mkdir(parents=True)
                data: dict = {"id": pid, "name": pid, "version": ver}
                if pid == "nvr":
                    data["mibeeNvrBinary"] = {"sourceBuild": {"goVersion": "go1.26.2"}}
                (pdir / "spec.json").write_text(json.dumps(data), encoding="utf-8")
            lock_path = source / "upstreams.lock.json"
            lock_path.write_text(json.dumps({"releaseAssets": {"songloft": {"goToolchain": "go1.26.3"}}}), encoding="utf-8")

            def catalog(pcbackup_ver: str, nvr_ver: str, songloft_ver: str, *, nvr_auto: bool = True) -> dict:
                return {"packages": [
                    {"id": "pcbackup", "version": pcbackup_ver},
                    {"id": "nvr", "version": nvr_ver, "autoUpdate": nvr_auto},
                    {"id": "songloft", "version": songloft_ver},
                ]}

            with patch.object(actions_release, "ALL_PLUGIN_IDS", ["pcbackup", "nvr", "songloft"]):
                # Only pcbackup changed -> skip Go setup even though nvr/songloft Go versions diverge.
                self.assertEqual(
                    actions_release.required_go_version("plugins-changed", catalog("0.9.0", "1.0.0", "1.0.0"), source=source),
                    "",
                )
                # Only nvr bumped -> install nvr's exact Go version.
                self.assertEqual(
                    actions_release.required_go_version("plugins-changed", catalog("1.0.0", "0.9.0", "1.0.0"), source=source),
                    "1.26.2",
                )
                # Only songloft bumped -> install songloft's exact Go version.
                self.assertEqual(
                    actions_release.required_go_version("plugins-changed", catalog("1.0.0", "1.0.0", "0.9.0"), source=source),
                    "1.26.3",
                )
                # nvr policy-only + songloft bumped -> only songloft needs Go.
                self.assertEqual(
                    actions_release.required_go_version(
                        "plugins-changed", catalog("1.0.0", "1.0.0", "0.9.0", nvr_auto=False), source=source,
                    ),
                    "1.26.3",
                )
                # Both nvr and songloft bumped with divergent Go versions -> fail closed.
                with self.assertRaisesRegex(ValueError, "release them separately"):
                    actions_release.required_go_version("plugins-changed", catalog("1.0.0", "0.9.0", "0.9.0"), source=source)
                # Both bumped when Go versions match -> return the shared version.
                lock_path.write_text(json.dumps({"releaseAssets": {"songloft": {"goToolchain": "go1.26.2"}}}), encoding="utf-8")
                self.assertEqual(
                    actions_release.required_go_version("plugins-changed", catalog("1.0.0", "0.9.0", "0.9.0"), source=source),
                    "1.26.2",
                )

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

    def test_sdk_release_rejects_missing_or_empty_release_notes(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            source = work / "src"
            (source / "hub").mkdir(parents=True)
            (source / "hub/VERSION").write_text("1.6.1\n", encoding="ascii")
            (source / "plugin_sdk").mkdir()
            (source / "plugin_sdk/VERSION").write_text("1.6.5\n", encoding="ascii")
            (source / "plugin_sdk/MIN_HUB_VERSION").write_text("1.3.2\n", encoding="ascii")

            # Hub and Windows companion release notes remain optional.
            hub_tag, _, _, _ = actions_release.release_info("hub", "abc1234", source=source)
            self.assertEqual(hub_tag, "v1.6.1")
            comp_tag, _, _, _ = actions_release.release_info("windows-companion", "abc1234", source=source)
            self.assertEqual(comp_tag, f"companion-v{actions_release.COMPANION_VERSION}")

            # Missing SDK release notes must fail fast in release_info, assemble, and publish.
            with self.assertRaisesRegex(ValueError, r"Missing required release notes file: docs/releases/sdk-v1\.6\.5\.md"):
                actions_release.release_info("plugin-sdk", "abc1234", source=source)

            private = work / "signing.pem"
            public = source / ".github/release-signing.pub"
            ensure_signing_key(private, public, create=True)
            stage = work / "stage-missing-notes"
            ns = argparse.Namespace(
                target="plugin-sdk", output=stage, signing_key=private,
                rehearsal=True, companion_zip=None, rclone_bin=None, mibee_nvr_bin=None,
            )
            with (patch.object(actions_release, "ROOT", source),
                  patch.object(actions_release, "OFFICIAL", public),
                  tempfile.TemporaryDirectory(dir=work) as s_tmp,
                  self.assertRaisesRegex(ValueError, r"Missing required release notes file: docs/releases/sdk-v1\.6\.5\.md")):
                actions_release.assemble(ns, "abc1234", Path(s_tmp))

            with (patch.object(actions_release, "ROOT", source),
                  patch.object(actions_release, "OFFICIAL", public),
                  tempfile.TemporaryDirectory(dir=work) as p_tmp,
                  self.assertRaisesRegex(ValueError, r"Missing required release notes file: docs/releases/sdk-v1\.6\.5\.md")):
                actions_release.publish("plugin-sdk", "abc1234", stage, Path(p_tmp))

            # Empty / whitespace-only SDK release notes must also fail fast.
            notes_path = source / "docs/releases/sdk-v1.6.5.md"
            notes_path.parent.mkdir(parents=True, exist_ok=True)
            notes_path.write_text("  \n\t\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, r"Release notes file is empty: docs/releases/sdk-v1\.6\.5\.md"):
                actions_release.release_info("plugin-sdk", "abc1234", source=source)

    def test_sdk_assemble_uses_build_release_and_blocks_forbidden_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            source = work / "src"
            source.mkdir()
            for directory in ("scripts", "hub", "plugin_sdk"):
                shutil.copytree(REPO_ROOT / directory, source / directory,
                                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            for name in ("LICENSE", "COPYING.md", ".gitattributes", sdk.PUBLISH_WORKFLOW):
                (source / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(REPO_ROOT / name, source / name)
            sdk_version = (source / sdk.VERSION_PATH).read_text(encoding="ascii").strip()
            (source / "docs/releases").mkdir(parents=True, exist_ok=True)
            (source / f"docs/releases/sdk-v{sdk_version}.md").write_text("- SDK 构建检查说明\n", encoding="utf-8")
            private = work / "signing.pem"
            public = source / ".github/release-signing.pub"
            ensure_signing_key(private, public, create=True)

            def git_raw(*args):
                return subprocess.check_output(
                    ["git", "-c", "core.autocrlf=false", "-c", "user.name=Fixture",
                     "-c", "user.email=test@example.test", *args],
                    cwd=source, text=True, encoding="utf-8",
                ).strip()

            git_raw("init", "-q", "-b", "main")
            # A file on disk or on a newer branch cannot repair a missing tagged workflow.
            git_raw("add", "plugin_sdk/VERSION")
            git_raw("commit", "-qm", "no reusable workflow")
            version = (source / sdk.VERSION_PATH).read_text(encoding="ascii").strip()
            with self.assertRaisesRegex(ValueError, "Missing .*publish-extension.yml"):
                sdk.build_release(work / "missing", source, version, "HEAD", private)
            git_raw("add", ".")
            git_raw("commit", "-qm", "clean sdk")
            clean_commit = git_raw("rev-parse", "HEAD")

            # Clean assemble must route through sdk.build_release and invoke verify_public_member.
            clean_stage = work / "stage-clean"
            clean_ns = argparse.Namespace(
                target="plugin-sdk", output=clean_stage, signing_key=private,
                rehearsal=True, companion_zip=None, rclone_bin=None, mibee_nvr_bin=None,
            )
            with (contextlib.chdir(source),
                  patch.object(actions_release, "ROOT", source),
                  patch.object(actions_release, "OFFICIAL", public),
                  patch.object(sdk, "build_release", wraps=sdk.build_release) as wrapped_build_release,
                  patch.object(verify_release, "verify_public_member", wraps=verify_release.verify_public_member) as wrapped_scan,
                  tempfile.TemporaryDirectory(dir=work) as s_tmp):
                actions_release.assemble(clean_ns, clean_commit, Path(s_tmp))
            self.assertEqual(wrapped_build_release.call_count, 1)
            self.assertGreater(wrapped_scan.call_count, 0)

            # Inject a private key marker into a packaged SDK member and commit it.
            cli_path = source / "plugin_sdk/cli.py"
            secret_marker = "-----BEGIN " + "PRIVATE KEY-----"
            cli_path.write_text(cli_path.read_text(encoding="utf-8") + f"\n# {secret_marker}\n", encoding="utf-8")
            git_raw("add", "plugin_sdk/cli.py")
            git_raw("commit", "-qm", "inject forbidden content")
            bad_commit = git_raw("rev-parse", "HEAD")

            bad_stage = work / "stage-bad"
            bad_ns = argparse.Namespace(
                target="plugin-sdk", output=bad_stage, signing_key=private,
                rehearsal=True, companion_zip=None, rclone_bin=None, mibee_nvr_bin=None,
            )
            with (contextlib.chdir(source),
                  patch.object(actions_release, "ROOT", source),
                  patch.object(actions_release, "OFFICIAL", public),
                  tempfile.TemporaryDirectory(dir=work) as s_tmp,
                  self.assertRaises(VerificationError)):
                actions_release.assemble(bad_ns, bad_commit, Path(s_tmp))
            self.assertEqual(list((bad_stage / "assets").iterdir()), [])

    def test_sdk_verify_release_rejects_signed_archive_with_secret_or_forbidden_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            private = work / "signing.pem"
            public = work / "signing.pub"
            ensure_signing_key(private, public, create=True)
            sdk_ver = (REPO_ROOT / sdk.VERSION_PATH).read_text(encoding="ascii").strip()
            min_hub = (REPO_ROOT / sdk.MIN_HUB_PATH).read_text(encoding="ascii").strip()
            arch_name, sig_name = sdk.release_names(sdk_ver)

            # 1. Validly signed archive containing a secret payload.
            secret_dir = work / "secret-dist"
            secret_dir.mkdir()
            secret_arch = secret_dir / arch_name
            sdk.build(secret_arch)
            with zipfile.ZipFile(secret_arch, "a") as zf:
                zf.writestr("plugin_sdk/leaked.txt", ("-----BEGIN " + "PRIVATE KEY-----\n").encode("ascii"))
            sign_detached(secret_arch, private, secret_dir / sig_name)
            with self.assertRaises(VerificationError):
                sdk.verify_release(secret_dir, sdk_ver, min_hub, public)

            # 2. Validly signed archive containing a forbidden file name (.env).
            forbidden_dir = work / "forbidden-dist"
            forbidden_dir.mkdir()
            forbidden_arch = forbidden_dir / arch_name
            sdk.build(forbidden_arch)
            with zipfile.ZipFile(forbidden_arch, "a") as zf:
                zf.writestr(".env", b"DEBUG=1\n")
            sign_detached(forbidden_arch, private, forbidden_dir / sig_name)
            with self.assertRaises(VerificationError):
                sdk.verify_release(forbidden_dir, sdk_ver, min_hub, public)

    def test_sdk_check_version_bump_enforces_version_update_on_packaged_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            (repo / "plugin_sdk").mkdir()
            (repo / "plugin_sdk/VERSION").write_text("1.6.1\n", encoding="ascii")
            (repo / "plugin_sdk/cli.py").write_text("def main():\n    return 0\n", encoding="utf-8")
            (repo / "LICENSE").write_text("GPLv3\n", encoding="utf-8")
            (repo / "COPYING.md").write_text("# Copying\n", encoding="utf-8")
            (repo / "README.md").write_text("# Demo\n", encoding="utf-8")

            def git_raw(*args):
                return subprocess.check_output(
                    ["git", "-c", "core.autocrlf=false", "-c", "user.name=Fixture",
                     "-c", "user.email=test@example.test", *args],
                    cwd=repo, text=True, encoding="utf-8",
                ).strip()

            git_raw("init", "-q", "-b", "main")
            git_raw("add", ".")
            git_raw("commit", "-qm", "base")
            base = git_raw("rev-parse", "HEAD")

            # Unrelated file change passes.
            (repo / "README.md").write_text("# Demo updated\n", encoding="utf-8")
            git_raw("add", "README.md")
            git_raw("commit", "-qm", "docs only")
            docs_commit = git_raw("rev-parse", "HEAD")
            self.assertEqual(sdk.check_version_bump(base, docs_commit, source=repo), [])

            # Packaged SDK file change without VERSION bump fails.
            (repo / "plugin_sdk/cli.py").write_text("def main():\n    return 1\n", encoding="utf-8")
            git_raw("add", "plugin_sdk/cli.py")
            git_raw("commit", "-qm", "edit sdk cli without bump")
            no_bump = git_raw("rev-parse", "HEAD")
            with self.assertRaisesRegex(ValueError, "plugin_sdk/cli.py"):
                sdk.check_version_bump(base, no_bump, source=repo)

            # Invalid new VERSION (non-3-part semver such as 1.6) fails.
            (repo / "plugin_sdk/VERSION").write_text("1.6\n", encoding="ascii")
            git_raw("add", "plugin_sdk/VERSION")
            git_raw("commit", "-qm", "invalid two-part sdk version")
            invalid_ver = git_raw("rev-parse", "HEAD")
            with self.assertRaisesRegex(ValueError, "Invalid SDK version"):
                sdk.check_version_bump(base, invalid_ver, source=repo)

            # Downgrading VERSION (1.6.1 -> 1.6.0) also fails.
            (repo / "plugin_sdk/VERSION").write_text("1.6.0\n", encoding="ascii")
            git_raw("add", "plugin_sdk/VERSION")
            git_raw("commit", "-qm", "downgrade sdk version")
            downgrade = git_raw("rev-parse", "HEAD")
            with self.assertRaisesRegex(ValueError, "without bumping"):
                sdk.check_version_bump(base, downgrade, source=repo)

            # Bumping VERSION (1.6.1 -> 1.6.2) passes.
            (repo / "plugin_sdk/VERSION").write_text("1.6.2\n", encoding="ascii")
            git_raw("add", "plugin_sdk/VERSION")
            git_raw("commit", "-qm", "bump sdk version")
            bumped = git_raw("rev-parse", "HEAD")
            self.assertEqual(sdk.check_version_bump(base, bumped, source=repo), ["plugin_sdk/cli.py"])

            # Mapped notices, shared modules, the template and its target all follow the same version.
            for extra_path in ("LICENSE", "COPYING.md", "hub/signing.py", "scripts/build_plugin_sdk.py",
                               sdk.CALLER_TEMPLATE, sdk.PUBLISH_WORKFLOW):
                git_raw("checkout", "-q", "--detach", base)
                (repo / extra_path).parent.mkdir(parents=True, exist_ok=True)
                (repo / extra_path).write_text(f"updated {extra_path}\n", encoding="utf-8")
                git_raw("add", extra_path)
                git_raw("commit", "-qm", f"edit {extra_path} without bump")
                extra_no_bump = git_raw("rev-parse", "HEAD")
                with self.assertRaisesRegex(ValueError, extra_path):
                    sdk.check_version_bump(base, extra_no_bump, source=repo)

                (repo / "plugin_sdk/VERSION").write_text("1.6.2\n", encoding="ascii")
                git_raw("add", "plugin_sdk/VERSION")
                git_raw("commit", "-qm", f"bump version for {extra_path}")
                extra_bumped = git_raw("rev-parse", "HEAD")
                self.assertEqual(sdk.check_version_bump(base, extra_bumped, source=repo), [extra_path])
                # A parallel change already consumed this version on the target branch.
                with self.assertRaisesRegex(ValueError, "without bumping"):
                    sdk.check_version_bump(bumped, extra_bumped, source=repo)

            # A version-only rollback must not make an immutable version reusable.
            git_raw("checkout", "-q", "--detach", base)
            (repo / sdk.VERSION_PATH).write_text("1.6.0\n", encoding="ascii")
            git_raw("commit", "-qam", "rollback SDK version")
            with self.assertRaisesRegex(ValueError, "without bumping"):
                sdk.check_version_bump(base, "HEAD", source=repo)

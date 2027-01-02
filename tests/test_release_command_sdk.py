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


class ReleaseCommandSdkTest(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()

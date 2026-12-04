#!/usr/bin/env python3
"""Prepare a signed first-party release locally and follow its GitHub Actions publication."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from hub.manifest import PLUGIN_ID_RE, SEMVER_RE
from hub.signing import SignatureError, ensure_signing_key, public_key_der_sha256, verify_detached
from hub.version import parse_version
from scripts.build_bootstrap import ARCHIVE_NAME, PUBLIC_KEY_NAME, SIGNATURE_NAME
from scripts import build_plugin_sdk as sdk
from scripts import publish_signed_release as publication
from scripts.prepare_catalog_branch import entry_from_asset, make_candidate

REPOSITORY = "zhao0349/xiaomi-nas-plugin-hub"
WORKFLOW = "publish-catalog.yml"
CATALOG_REF = "refs/heads/catalog"


def output(*args: str | Path, cwd: Path = REPO_ROOT, stdin: str | None = None) -> str:
    proc = subprocess.run(args, cwd=cwd, input=stdin, capture_output=True, text=True, encoding="utf-8")
    if proc.returncode:
        raise RuntimeError(proc.stderr.strip() or proc.stdout.strip() or f"{args[0]} exited {proc.returncode}")
    return proc.stdout.strip()


def git(cwd: Path, *args: str | Path) -> str:
    # The signature covers the exact JSON bytes, including its line endings on Windows.
    return output("git", "-c", "core.autocrlf=false", *args, cwd=cwd)


def remote_head(cwd: Path, ref: str) -> str:
    result = git(cwd, "ls-remote", "--refs", "origin", ref)
    return result.split()[0] if result else ""


def catalog_checkout(origin: str, path: Path) -> str:
    git(path.parent, "init", "--quiet", str(path))
    git(path, "remote", "add", "origin", origin)
    if not remote_head(path, CATALOG_REF):
        return ""
    git(path, "fetch", "--quiet", "--no-tags", "--depth=1", "origin", CATALOG_REF)
    git(path, "checkout", "--quiet", "--detach", "FETCH_HEAD")
    return git(path, "rev-parse", "HEAD")


def ensure_source_tag(source: Path, tag: str, commit: str) -> None:
    ref = "refs/tags/" + tag
    if not remote_head(source, ref):
        git(source, "push", "origin", f"{commit}:{ref}")
    git(source, "fetch", "--quiet", "--no-tags", "origin", ref)
    if git(source, "rev-parse", "FETCH_HEAD^{commit}") != commit:
        raise ValueError(f"Published tag {tag} points to a different source commit")


def existing_release(tag: str) -> dict | None:
    proc = subprocess.run(["gh", "release", "view", tag, "-R", REPOSITORY, "--json", "isDraft,assets"],
                          capture_output=True, text=True, encoding="utf-8")
    if not proc.returncode:
        return json.loads(proc.stdout)
    if "release not found" in proc.stderr.lower():
        return None
    raise RuntimeError(proc.stderr.strip())


def stage_assets(tag: str, commit: str, release: dict | None, assets: list[Path], title: str, notes: str) -> None:
    if release is None:
        output("gh", "release", "create", tag, "-R", REPOSITORY, "--draft", "--verify-tag", "--target", commit,
               "--latest=false", "--title", title, "--notes", notes, *assets)
        return
    if not release["isDraft"]:
        raise ValueError(f"Published release {tag} is missing assets; publish a new version")
    expected = {path.name: path for path in assets}
    existing = {a["name"] for a in release["assets"]}
    if existing - expected.keys() or any(a["state"].lower() != "uploaded" for a in release["assets"]):
        raise ValueError(f"Draft {tag} has unexpected or unfinished assets; inspect the draft before retrying")
    missing = [path for path in assets if path.name not in existing]
    if not missing:
        return
    if existing and ARCHIVE_NAME in expected:
        # Authenticate the exact combination of retained and missing assets before uploading anything.
        with tempfile.TemporaryDirectory() as tmp:
            sdk_names = sdk.release_names(tag[1:])
            includes_sdk = sdk_names[0] in expected
            if includes_sdk:
                minimum = json.loads(expected[sdk_names[1]].read_bytes())["minHubVersion"]
            for name in existing:
                output("gh", "release", "download", tag, "-R", REPOSITORY, "--pattern", name, "--dir", tmp)
                expected[name] = Path(tmp) / name
            if public_key_der_sha256(expected[PUBLIC_KEY_NAME]) != public_key_der_sha256(REPO_ROOT / ".github/release-signing.pub"):
                raise ValueError(f"Draft {tag} contains a different public key")
            try:
                verify_detached(expected[ARCHIVE_NAME], expected[SIGNATURE_NAME], expected[PUBLIC_KEY_NAME])
            except SignatureError as exc:
                raise ValueError(
                    f"Draft {tag} contains an archive or signature that does not match the missing assets. "
                    "Recover the original signed set before retrying."
                ) from exc
            if publication.MANIFEST_NAME in expected:
                publication.verify_stable_files(tag[1:], expected[ARCHIVE_NAME], expected[publication.MANIFEST_NAME],
                                                expected[publication.SIGNATURE_NAME], expected[PUBLIC_KEY_NAME])
            if includes_sdk:
                for path in missing:
                    if path.name in sdk_names:
                        shutil.copyfile(path, Path(tmp) / path.name)
                sdk.verify_release(Path(tmp), tag[1:], commit, minimum, expected[PUBLIC_KEY_NAME])
    output("gh", "release", "upload", tag, "-R", REPOSITORY, *missing)


def dispatch(tag: str, candidate: str, default_branch: str) -> bool:
    endpoint = f"repos/{REPOSITORY}/actions/workflows/{WORKFLOW}/dispatches"
    payload = {"ref": default_branch, "inputs": {"tag": tag, "candidate": candidate}}
    run = json.loads(output("gh", "api", endpoint, "-X", "POST", "-H", "X-GitHub-Api-Version: 2026-03-10",
                            "--input", "-", stdin=json.dumps(payload)))
    run_id = str(run["workflow_run_id"])
    print(run["html_url"], flush=True)
    watched = subprocess.run(["gh", "run", "watch", run_id, "-R", REPOSITORY, "--compact", "--exit-status"])
    if not watched.returncode:
        return True
    conclusion = output("gh", "run", "view", run_id, "-R", REPOSITORY, "--json", "conclusion", "--jq", ".conclusion")
    if conclusion != "failure":
        raise RuntimeError(f"Release run {run_id} ended with {conclusion or 'no confirmed result'}")
    return False


def push_candidate(base: Path, snapshot: Path, tag: str, already_public: bool) -> str | None:
    candidate_ref = "refs/heads/catalog-candidates/" + tag
    shutil.copytree(snapshot, base, dirs_exist_ok=True)
    git(base, "add", "--", "catalog.json", "catalog.json.sig", "icons")
    changed = bool(git(base, "diff", "--cached", "--name-only"))
    if not changed and already_public:
        return None
    if changed:
        git(base, "-c", "user.name=Plugin Hub Releases", "-c", "user.email=release@users.noreply.github.com",
            "commit", "--quiet", "-m", f"Publish {tag}")
    candidate = git(base, "rev-parse", "HEAD")
    previous_candidate = remote_head(base, candidate_ref)
    git(base, "push", f"--force-with-lease={candidate_ref}:{previous_candidate}",
        "origin", f"{candidate}:{candidate_ref}")
    return candidate


def publish_plugin_index(origin: str, asset: Path, entry: dict, public_key: Path, signing_key: Path,
                         default_branch: str, *, already_public: bool) -> None:
    tag = entry["releaseTag"]
    while True:
        with tempfile.TemporaryDirectory(prefix="xmhub-catalog-") as tmp:
            work = Path(tmp)
            base = work / "branch"
            parent = catalog_checkout(origin, base)
            snapshot = work / "signed"
            make_candidate(current=base if parent else None, entry=entry, asset=asset, tag=tag,
                           public_key=public_key, signing_key=signing_key, output=snapshot)
            candidate = push_candidate(base, snapshot, tag, already_public)
            if candidate is None:
                return
            if dispatch(tag, candidate, default_branch):
                return
            if remote_head(base, CATALOG_REF) == parent:
                raise RuntimeError(f"Publication failed for {tag}; see the Actions run above")
            print("The catalog advanced during publication. Reapplying this plugin to the new catalog.", flush=True)
            latest = existing_release(tag)
            already_public = latest is not None and not latest["isDraft"]


def plugin_channel(source: Path, pid: str) -> str:
    spec = json.loads((source / "adapters" / pid / "spec.json").read_bytes())
    return spec.get("channel") or ("candidate" if "-rc" in spec["version"] else "stable")


def release_info(source: Path, target: str, commit: str) -> tuple[str, list[str], str, str]:
    source_url = f"https://github.com/{REPOSITORY}/blob/{commit}"
    if target == "hub":
        version = (source / "hub/VERSION").read_text(encoding="ascii").strip()
        parse_version(version)
        tag = "v" + version
        names = [ARCHIVE_NAME, SIGNATURE_NAME, PUBLIC_KEY_NAME, *publication.STABLE_FILES]
        if (source / sdk.MIN_HUB_PATH).is_file():
            names.extend(sdk.release_names(version))
        title = f"Xiaomi NAS Plugin Hub {version}"
        notes = f"首次安装或更新市场，请下载下方的安装包、签名与公钥。[本版安装指南]({source_url}/docs/INSTALL.md)"
        if (source / sdk.MIN_HUB_PATH).is_file():
            notes += f"\n\n插件作者可下载同版 SDK 和已签名元数据。[下载、验签与首次发布]({source_url}/docs/EXTENSION_DEVELOPMENT.md)"
        notes_file = source / "docs" / "releases" / (tag + ".md")
        if notes_file.is_file():
            notes += "\n\n" + notes_file.read_text(encoding="utf-8").strip()
    else:
        pid = target
        if not PLUGIN_ID_RE.fullmatch(pid):
            raise ValueError("Invalid plugin ID")
        spec = json.loads((source / "adapters" / pid / "spec.json").read_bytes())
        version = spec["version"]
        if spec["id"] != pid or not SEMVER_RE.fullmatch(version):
            raise ValueError("Invalid plugin identity or version in the release commit")
        tag = f"plugin-{pid}-v{version}"
        names = [f"{pid}-{version}.mihub"]
        title = f"{spec['name']} {version}"
        notes = "可在社区市场中安装或更新，也可下载 .mihub 附件后在市场菜单中选择「手动安装」。"
        if (source / "adapters" / pid / "licenses").is_dir():
            notes += f"\n\n[随包组件许可与源码说明](https://github.com/{REPOSITORY}/tree/{commit}/adapters/{pid}/licenses)"
    return tag, names, title, notes


def publish(args: argparse.Namespace) -> None:
    key = args.signing_key.resolve()
    if key.is_relative_to(REPO_ROOT) or not key.is_file():
        raise ValueError("Use the existing official signing key from outside the repository")
    origin = git(REPO_ROOT, "remote", "get-url", "--push", "origin")
    if origin.removesuffix(".git").lower() not in {
        "https://github.com/" + REPOSITORY.lower(), "git@github.com:" + REPOSITORY.lower(),
        "ssh://git@github.com/" + REPOSITORY.lower(),
    }:
        raise ValueError(f"The origin push URL must point to {REPOSITORY}")
    default_branch = output("gh", "repo", "view", REPOSITORY, "--json", "defaultBranchRef",
                            "--jq", ".defaultBranchRef.name")
    commit = git(REPO_ROOT, "rev-parse", "--verify", "--end-of-options", args.ref + "^{commit}")
    with tempfile.TemporaryDirectory(prefix="xmhub-release-") as tmp:
        work = Path(tmp)
        public_key = work / "signer.pub"
        if ensure_signing_key(key, public_key) != public_key_der_sha256(REPO_ROOT / ".github/release-signing.pub"):
            raise ValueError("The signing key does not match the official release public key")
        source = work / "source"
        git(work, "clone", "--quiet", "--local", "--no-hardlinks", "--no-checkout", str(REPO_ROOT), str(source))
        git(source, "remote", "set-url", "origin", origin)
        git(source, "checkout", "--quiet", "--detach", commit)
        release_dir = work / "assets"
        release_dir.mkdir()
        pid = None if args.kind == "hub" else args.plugin_id
        tag, names, title, notes = release_info(source, pid or "hub", commit)
        release = existing_release(tag)
        uploaded = {a["name"] for a in (release or {}).get("assets", []) if a["state"].lower() == "uploaded"}
        complete = set(names) <= uploaded
        if release and not release["isDraft"] and not complete:
            raise ValueError(f"Published release {tag} is immutable; seed a legacy Hub index separately or publish a new version")
        if not complete:
            command = [sys.executable]
            if args.kind == "hub":
                branch = work / "index"
                parent = catalog_checkout(origin, branch)
                command += ["scripts/build_bootstrap.py", "--ref", commit]
                if parent:
                    command += ["--catalog-dir", str(branch)]
            else:
                command += ["scripts/build_catalog.py", "--release-plugin", pid, "--release-tag", tag]
                for option in ("rclone_bin", "mibee_nvr_bin"):
                    binary = getattr(args, option)
                    if binary:
                        command += ["--" + option.replace("_", "-"), str(binary.resolve())]
            subprocess.run([*command, "--signing-key", str(key), "--output", str(release_dir)], cwd=source, check=True)
            if args.kind == "hub" and (source / sdk.MIN_HUB_PATH).is_file():
                sdk.build_release(release_dir, source, tag[1:], commit, key)
            if args.kind == "hub":
                for name in sorted(uploaded.intersection(names)):
                    output("gh", "release", "download", tag, "-R", REPOSITORY, "--pattern", name,
                           "--dir", release_dir, "--clobber")
                publication.verify_bootstrap(release_dir, tag[1:], public_key_der_sha256(public_key))
                publication.prepare_stable_files(release_dir, tag[1:], key)
                publication.verify_stable_files(tag[1:], release_dir / ARCHIVE_NAME, release_dir / publication.MANIFEST_NAME,
                                                release_dir / publication.SIGNATURE_NAME, public_key)
        ensure_source_tag(source, tag, commit)
        if not complete:
            stage_assets(tag, commit, release, [release_dir / name for name in names], title, notes)
        if args.kind == "hub":
            if not dispatch(tag, "", default_branch):
                raise RuntimeError(f"Hub publication failed for {tag}; see the Actions run above")
        else:
            asset = release_dir / names[0]
            if complete:
                output("gh", "release", "download", tag, "-R", REPOSITORY, "--pattern", asset.name, "--dir", str(release_dir))
            channel = plugin_channel(source, pid)
            entry, _ = entry_from_asset(asset, tag, public_key, channel)
            publish_plugin_index(origin, asset, entry, public_key, key, default_branch,
                                 already_public=bool(release and not release["isDraft"]))
        print(f"Published https://github.com/{REPOSITORY}/releases/tag/{tag}", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="kind", required=True)
    hub = sub.add_parser("hub", help="Publish the Hub version recorded at the selected commit")
    plugin = sub.add_parser("plugin", help="Publish one first-party plugin and update its market entry")
    plugin.add_argument("plugin_id")
    plugin.add_argument("--rclone-bin", type=Path)
    plugin.add_argument("--mibee-nvr-bin", type=Path)
    for cmd in (hub, plugin):
        cmd.add_argument("--ref", default="HEAD", help="Release source commit, branch, or tag")
        cmd.add_argument("--signing-key", type=Path, default=os.environ.get("XMHUB_SIGNING_KEY"),
                         required=not os.environ.get("XMHUB_SIGNING_KEY"), help="Local release key (or XMHUB_SIGNING_KEY)")
    try:
        publish(parser.parse_args())
    except (OSError, ValueError, RuntimeError, SignatureError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"Release failed: {exc}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())

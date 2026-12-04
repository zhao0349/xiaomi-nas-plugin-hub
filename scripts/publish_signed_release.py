#!/usr/bin/env python3
"""Verify a prepared GitHub draft, publish it, then advance its signed catalog candidate."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from hub.manifest import PLUGIN_ID_RE, SEMVER_RE, load_verified_catalog
from hub.signing import public_key_der_sha256, sha256_digest, verify_detached
from hub.version import parse_version
from scripts.prepare_catalog_branch import verify_candidate
from scripts import build_plugin_sdk as sdk

BOOTSTRAP = "xmhub-bootstrap.tar.gz"
PUBLIC_KEY = "repository-public.pem"
CATALOG_REF = "refs/heads/catalog"
SHA_RE = re.compile(r"[0-9a-f]{40}")


def command(*args: str) -> str:
    return subprocess.check_output(args, text=True, encoding="utf-8").strip()


def fetch_ref(name: str) -> str:
    command("git", "fetch", "--no-tags", "origin", name)
    return command("git", "rev-parse", "FETCH_HEAD^{commit}")


def branch_head(ref: str) -> str | None:
    if not command("git", "ls-remote", "--refs", "origin", ref):
        return None
    return fetch_ref(ref)


def export_index(commit: str, destination: Path) -> Path:
    destination.mkdir()
    (destination / "icons").mkdir()
    for line in command("git", "ls-tree", "-r", commit).splitlines():
        metadata, name = line.split("\t", 1)
        mode, kind, oid = metadata.split()
        if (mode != "100644" or kind != "blob" or
                name not in ("catalog.json", "catalog.json.sig") and
                not re.fullmatch(r"icons/[a-z0-9][a-z0-9-]{2,39}\.png", name)):
            raise ValueError(f"Unexpected candidate catalog entry: {name}")
        (destination / name).write_bytes(subprocess.check_output(["git", "cat-file", "blob", oid]))
    return destination


def source_version(tag: str, commit: str) -> tuple[str | None, str, bool]:
    if tag.startswith("v"):
        version = tag[1:]
        parse_version(version)
        if command("git", "show", f"{commit}:hub/VERSION") != version:
            raise ValueError("Hub version differs from the tagged source")
        return None, version, False
    match = re.fullmatch(r"plugin-(.+)-v(\d+\..+)", tag)
    if not match or not PLUGIN_ID_RE.fullmatch(match[1]) or not SEMVER_RE.fullmatch(match[2]):
        raise ValueError("Invalid plugin release tag")
    plugin_id, version = match.groups()
    spec = json.loads(command("git", "show", f"{commit}:adapters/{plugin_id}/spec.json"))
    if (spec["id"], spec["version"]) != (plugin_id, version):
        raise ValueError("Plugin version differs from the tagged source")
    channel = spec.get("channel") or ("candidate" if "-rc" in version else "stable")
    return plugin_id, version, channel != "stable"


def verify_bootstrap(directory: Path, version: str, fingerprint: str) -> None:
    if public_key_der_sha256(directory / PUBLIC_KEY) != fingerprint:
        raise ValueError("Hub public key differs from the repository release trust anchor")
    archive = directory / BOOTSTRAP
    verify_detached(archive, directory / (BOOTSTRAP + ".sig"), directory / PUBLIC_KEY)
    with tarfile.open(archive, "r:gz") as package:
        for name, expected in (("hub/VERSION", version), ("hub/official-release-key.sha256", fingerprint)):
            member = package.getmember(name)
            if not member.isfile() or member.size > 256 or package.extractfile(member).read().decode().strip() != expected:
                raise ValueError(f"Unexpected {name} in signed bootstrap")


def check_latest_hub(repo: str, version: str) -> None:
    try:
        with urllib.request.urlopen(f"https://api.github.com/repos/{repo}/releases/latest", timeout=30) as response:
            latest = json.load(response)["tag_name"]
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return
        raise
    if parse_version(version) <= parse_version(latest.removeprefix("v")):
        raise ValueError(f"Hub v{version} must be newer than the current Latest release {latest}")


def confirm_public_assets(repo: str, tag: str, assets: Path) -> None:
    """The raw index must only advertise bytes available to an unauthenticated NAS."""
    for path in sorted(assets.iterdir()):
        expected = sha256_digest(path)
        url = f"https://github.com/{repo}/releases/download/{tag}/{path.name}"
        for attempt in range(5):
            try:
                with urllib.request.urlopen(url, timeout=30) as response:
                    digest = hashlib.file_digest(response, "sha256").hexdigest()
                break
            except (urllib.error.URLError, TimeoutError):
                if attempt == 4:
                    raise
                time.sleep(2 ** attempt)
        if expected != digest:
            raise ValueError(f"Public asset bytes have changed: {path.name}")


def prepare_update(tag: str, sha: str, plugin: str, key: Path, asset: Path, work: Path) -> tuple[str | None, bool]:
    current = branch_head(CATALOG_REF)
    proposal = branch_head(f"refs/heads/catalog-candidates/{tag}")
    if proposal != sha:
        if current and subprocess.run(["git", "cat-file", "-e", sha], stderr=subprocess.DEVNULL).returncode == 0:
            if subprocess.run(["git", "merge-base", "--is-ancestor", sha, current]).returncode == 0:
                # An already-published candidate remains reachable after its short-lived ref is deleted.
                proposal = sha
        if proposal != sha:
            if proposal is None and current:
                deployed = export_index(current, work / "published")
                verify_candidate(current=deployed, candidate=deployed, asset=asset, tag=tag, public_key=key)
                return current, False
            raise ValueError("Candidate branch no longer points at the requested commit")
    parents = command("git", "show", "-s", "--format=%P", sha).split()
    if len(parents) > 1:
        raise ValueError("The catalog candidate must have at most one parent")
    base = parents[0] if parents else None
    previous = export_index(base, work / "base") if base else None
    candidate = export_index(sha, work / "candidate")
    verify_candidate(current=previous, candidate=candidate, asset=asset, tag=tag, public_key=key)
    if current == base:
        return base, True
    # A retry may follow this publication and several subsequent plugin releases.
    if current:
        ancestor = subprocess.run(["git", "merge-base", "--is-ancestor", sha, current])
        if ancestor.returncode == 0:
            return current, False
        if ancestor.returncode != 1:
            ancestor.check_returncode()
        published = load_verified_catalog(export_index(current, work / "published"), key)
        verified = load_verified_catalog(candidate, key)
        entry = next(pkg for pkg in verified["packages"] if pkg["id"] == plugin)
        if entry in published["packages"]:
            return current, False
    raise ValueError("CATALOG_BASE_CHANGED: rebuild the candidate on the current catalog and retry this tag")


def publish(tag: str, sha: str, repo: str, key: Path, work: Path) -> None:
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]{0,127}", tag):
        raise ValueError("Invalid release tag")
    commit = fetch_ref(f"refs/tags/{tag}")
    plugin, version, prerelease = source_version(tag, commit)
    if (plugin and not SHA_RE.fullmatch(sha)) or (not plugin and sha):
        raise ValueError("A candidate commit is required only for a plugin release")
    info = json.loads(command("gh", "release", "view", tag, "--repo", repo, "--json",
                              "tagName,targetCommitish,isDraft,assets"))
    if info["tagName"] != tag or (SHA_RE.fullmatch(info["targetCommitish"]) and info["targetCommitish"] != commit):
        raise ValueError("Release does not match its source tag")
    names = {asset["name"] for asset in info["assets"]}
    plugin_name = f"{plugin}-{version}.mihub"
    expected = {plugin_name} if plugin else {BOOTSTRAP, BOOTSTRAP + ".sig", PUBLIC_KEY}
    minimum = None
    if not plugin and command("git", "ls-tree", "--name-only", commit, "--", sdk.MIN_HUB_PATH):
        minimum = command("git", "show", f"{commit}:{sdk.MIN_HUB_PATH}")
        expected.update(sdk.release_names(version))
    if names != expected:
        raise ValueError(f"Expected exactly {sorted(expected)} on release {tag}")
    directory = work / "assets"
    directory.mkdir()
    command("gh", "release", "download", tag, "--repo", repo, "--dir", str(directory))
    if {path.name for path in directory.iterdir()} != expected:
        raise ValueError("The Release attachments changed during download; retry with the completed draft")
    if plugin:
        base, advance = prepare_update(tag, sha, plugin, key, directory / plugin_name, work)
    else:
        verify_bootstrap(directory, version, public_key_der_sha256(key))
        if minimum is not None:
            sdk.verify_release(directory, version, commit, minimum, key)
        advance = False
    if info["isDraft"]:
        if not plugin:
            check_latest_hub(repo, version)
        command("gh", "release", "edit", tag, "--repo", repo, "--verify-tag", "--draft=false",
                "--latest=false" if plugin else "--latest=true",
                "--prerelease=true" if prerelease else "--prerelease=false")
    confirm_public_assets(repo, tag, directory)
    if advance:
        refspec = f"{sha}:{CATALOG_REF}"
        push = subprocess.run(["git", "push", f"--force-with-lease={CATALOG_REF}:{base or ''}", "origin", refspec])
        if push.returncode:
            actual = branch_head(CATALOG_REF)
            if actual == base:
                push.check_returncode()
            if actual != sha:
                raise RuntimeError("CATALOG_BASE_CHANGED: catalog advanced; rebuild the candidate and retry")
    if plugin:
        temporary_ref = f"refs/heads/catalog-candidates/{tag}"
        cleanup = subprocess.run(["git", "push", f"--force-with-lease={temporary_ref}:{sha}", "origin", f":{temporary_ref}"],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if cleanup.returncode:
            print("Candidate ref was already removed, moved, or could not be removed")
    print(f"RELEASE_READY {tag}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--candidate", default="")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        publish(args.tag, args.candidate, os.environ["GITHUB_REPOSITORY"], ROOT / ".github/release-signing.pub", Path(tmp))


if __name__ == "__main__":
    main()

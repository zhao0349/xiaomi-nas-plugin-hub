#!/usr/bin/env python3
"""Assemble, sign and publish the Hub release selected by the Actions checkout."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from companion.pcbackup import __version__ as COMPANION_VERSION
from hub.signing import ensure_signing_key, public_key_der_sha256, sha256_digest, verify_detached
from hub.version import HUB_VERSION, parse_version
from scripts.build_bootstrap import ARCHIVE_NAME, PUBLIC_KEY_NAME, SIGNATURE_NAME, build_bootstrap
from scripts.build_catalog import build_catalog
from scripts.build_pcbackup_companion import sign_companion_zip
from scripts.prepare_catalog_branch import prepare_catalog_branch
from scripts.verify_pcbackup_companion import verify_companion_release
from scripts.verify_release import verify_release_catalog

TAG = f"v{HUB_VERSION}"
COMPANION = f"xiaomi-pcbackup-companion-{COMPANION_VERSION}-win-x64.zip"
SOURCE_PREFIX = f"xiaomi-nas-plugin-hub-{HUB_VERSION}"
SOURCE = f"{SOURCE_PREFIX}-source.zip"
ASSETS = {
    ARCHIVE_NAME, SIGNATURE_NAME, PUBLIC_KEY_NAME, SOURCE, COMPANION, COMPANION + ".sig",
    "companion-release.json", "companion-release.json.sig", "companion-public.pem",
    "companion-public.sha256", "SHA256SUMS.txt",
}


def verify_assets(directory: Path, pin: str, repo: str, signing_mode: str) -> set[str]:
    if public_key_der_sha256(directory / PUBLIC_KEY_NAME) != pin:
        raise ValueError("Bootstrap signing identity does not match the expected fingerprint")
    verify_detached(directory / ARCHIVE_NAME, directory / SIGNATURE_NAME, directory / PUBLIC_KEY_NAME)
    with tempfile.TemporaryDirectory() as temporary:
        index = Path(temporary) / "index"
        prepare_catalog_branch(directory, TAG, index)
        packages = json.loads((index / "catalog.json").read_bytes())["packages"]
    expected = ASSETS | {"catalog.json", "catalog.json.sig"} | {p["assetName"] for p in packages}
    if {p.name for p in directory.iterdir()} != expected:
        raise ValueError("Release assets differ from the signed catalog and distribution files")
    verify_companion_release(release_dir=directory, expected_public_key_sha256=pin)
    manifest = json.loads((directory / "companion-release.json").read_text(encoding="utf-8"))
    if (manifest["signingMode"], manifest["version"], manifest["downloadUrl"]) != (
        signing_mode, COMPANION_VERSION, f"https://github.com/{repo}/releases/download/{TAG}/{COMPANION}"
    ):
        raise ValueError("Companion release identity, version or download URL does not match this release")
    return expected


def assemble(args, repo: str, commit: str) -> None:
    key = args.signing_key.resolve()
    output = args.output.resolve()
    if args.companion_zip.name != COMPANION:
        raise ValueError(f"Expected Windows artifact {COMPANION}")
    if key.is_relative_to(ROOT) or key.is_relative_to(output):
        raise ValueError("Keep the release key outside the checkout and output directory")
    mode = "ci-ephemeral-test-key" if args.rehearsal else "release-key"
    with tempfile.TemporaryDirectory(prefix="xmhub-release-") as tmp:
        stage = Path(tmp)
        pin = ensure_signing_key(key, stage / "public.pem")
        if not args.rehearsal and pin != os.environ["RELEASE_PUBLIC_KEY_SHA256"]:
            raise ValueError("Signing key does not match the official release fingerprint")
        catalog = stage / "catalog"
        build_catalog(catalog, key, rclone_bin=args.rclone_bin, mibee_nvr_bin=args.mibee_nvr_bin)
        verify_release_catalog(catalog)
        build_bootstrap(commit, key, catalog, output)
    shutil.copyfile(args.companion_zip, output / COMPANION)
    sign_companion_zip(
        output / COMPANION, signing_key=key, signing_mode=mode,
        download_url=f"https://github.com/{repo}/releases/download/{TAG}/{COMPANION}",
    )
    subprocess.run(
        ["git", "-c", "core.autocrlf=false", "archive", "--format=zip", f"--prefix={SOURCE_PREFIX}/",
         "-o", str(output / SOURCE), commit], cwd=ROOT, check=True,
    )
    expected = verify_assets(output, pin, repo, mode)
    print(f"Verified {len(expected)} assets for {TAG} at {commit} ({mode})")


def gh_api(repo: str, route: str, *, optional: bool = False):
    run = subprocess.run(["gh", "api", f"repos/{repo}/{route}"], capture_output=True, encoding="utf-8")
    if run.returncode and optional and "(HTTP 404)" in run.stderr:
        return None
    if run.returncode:
        raise RuntimeError(run.stderr.strip())
    return json.loads(run.stdout)


def check_target(repo: str, commit: str, *, allow_published: bool = False):
    ref = gh_api(repo, f"git/ref/tags/{TAG}", optional=True)
    if ref and gh_api(repo, f"commits/{TAG}")["sha"] != commit:
        raise ValueError(f"Tag {TAG} already points to another commit")
    # The list endpoint includes untagged drafts for callers with push access.
    pages = subprocess.check_output(
        ["gh", "api", "--paginate", "--slurp", f"repos/{repo}/releases?per_page=100"], encoding="utf-8",
    )
    matches = [r for page in json.loads(pages) for r in page if r["tag_name"] == TAG]
    if len(matches) > 1:
        raise ValueError(f"Multiple releases claim {TAG}")
    release = matches[0] if matches else None
    if release and release["draft"] and release["target_commitish"] != commit:
        raise ValueError(f"Existing draft for {TAG} targets a different commit")
    if release and not release["draft"] and not allow_published:
        raise ValueError(f"{TAG} is already public")
    latest = gh_api(repo, "releases/latest", optional=True)
    if latest and latest["tag_name"] != TAG:
        if parse_version(HUB_VERSION) <= parse_version(latest["tag_name"].removeprefix("v")):
            raise ValueError(f"{TAG} must be newer than the current latest release")
    return release


def matching_assets(assets: list[dict], expected: dict[str, str]) -> set[str]:
    found = set()
    for asset in assets:
        name = asset["name"]
        if name in found or name not in expected or asset["state"] != "uploaded" or asset["digest"] != expected[name]:
            raise ValueError(f"Remote asset conflicts with this run: {name}")
        found.add(name)
    return found


def publish(directory: Path, repo: str, commit: str) -> None:
    pin = os.environ["RELEASE_PUBLIC_KEY_SHA256"]
    expected = verify_assets(directory, pin, repo, "release-key")
    desired = {name: "sha256:" + sha256_digest(directory / name) for name in expected}
    release = check_target(repo, commit, allow_published=True)
    if not release:
        tree = f"https://github.com/{repo}/blob/{TAG}"
        notes = (f"[首次安装与验签]({tree}/docs/INSTALL.md) · [验证范围]({tree}/docs/VALIDATION.md) · "
                 f"[第三方源码与重建说明]({tree}/docs/UPSTREAMS.md) · "
                 f"[本版对应源码](https://github.com/{repo}/releases/download/{TAG}/{SOURCE})")
        subprocess.run(["gh", "release", "create", TAG, "--repo", repo, "--target", commit, "--draft",
                        "--title", f"Xiaomi NAS Plugin Hub {HUB_VERSION}", "--notes", notes, "--generate-notes"], check=True)
        release = check_target(repo, commit)
    if not release:
        raise ValueError(f"Could not locate draft for {TAG}")
    found = matching_assets(release["assets"], desired)
    if release["draft"]:
        for name in sorted(expected - found):
            subprocess.run(["gh", "release", "upload", TAG, str(directory / name), "--repo", repo], check=True)
        draft = check_target(repo, commit)
        if not draft or draft["id"] != release["id"] or matching_assets(draft["assets"], desired) != expected:
            raise ValueError("Draft assets are incomplete")
        subprocess.run(["gh", "release", "edit", TAG, "--repo", repo, "--draft=false", "--prerelease=false",
                        "--latest"], check=True)
    elif found != expected:
        raise ValueError("Existing public release differs from this run")
    if gh_api(repo, f"commits/{TAG}")["sha"] != commit:
        raise ValueError("Published tag does not resolve to the selected commit")
    with urllib.request.urlopen(f"https://api.github.com/repos/{repo}/releases/latest", timeout=60) as stream:
        latest = json.load(stream)
    if latest["id"] != release["id"] or matching_assets(latest["assets"], desired) != expected:
        raise ValueError("The anonymous latest release does not match the signed assets")
    with tempfile.TemporaryDirectory(prefix="xmhub-public-download-") as tmp:
        downloaded = Path(tmp)
        for asset in latest["assets"]:
            destination = downloaded / asset["name"]
            with urllib.request.urlopen(asset["browser_download_url"], timeout=60) as source, destination.open("wb") as target:
                shutil.copyfileobj(source, target)
            if "sha256:" + sha256_digest(destination) != desired[destination.name]:
                raise ValueError(f"Public download digest mismatch: {destination.name}")
        verify_assets(downloaded, pin, repo, "release-key")
    print(f"Verified all {len(expected)} public downloads: {latest['html_url']}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check-target")
    build = commands.add_parser("assemble")
    for name in ("signing-key", "companion-zip", "rclone-bin", "mibee-nvr-bin", "output"):
        build.add_argument("--" + name, type=Path, required=True)
    build.add_argument("--rehearsal", action="store_true")
    commands.add_parser("publish").add_argument("--assets", type=Path, required=True)
    args = parser.parse_args()
    repo, commit = os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_SHA"]
    parse_version(HUB_VERSION)
    if subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip() != commit:
        raise ValueError("Checkout does not match GITHUB_SHA")
    if args.command == "assemble":
        assemble(args, repo, commit)
    elif args.command == "publish":
        publish(args.assets, repo, commit)
    else:
        check_target(repo, commit)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, RuntimeError, OSError) as error:
        sys.exit(str(error))

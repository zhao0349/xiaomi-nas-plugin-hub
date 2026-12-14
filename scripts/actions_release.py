#!/usr/bin/env python3
"""Prepare and publish one signed artifact set from the protected Actions checkout."""

import argparse
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from companion.pcbackup import __version__ as COMPANION_VERSION
from hub.signing import ensure_signing_key, public_key_der_sha256, sha256_digest
from scripts import publish_release as maintainer
from scripts import publish_signed_release as publication
from scripts import build_plugin_sdk as sdk
from scripts.build_bootstrap import build_bootstrap
from scripts.build_catalog import ALL_PLUGIN_IDS, build_plugin_release
from scripts.build_pcbackup_companion import sign_companion_zip
from scripts.prepare_catalog_branch import entry_from_asset, make_candidate, verify_candidate
from scripts.verify_pcbackup_companion import verify_companion_release


OFFICIAL = ROOT / ".github/release-signing.pub"
COMPANION = "windows-companion"
ZIP = f"xiaomi-pcbackup-companion-{COMPANION_VERSION}-win-x64.zip"


def release_info(target: str, commit: str):
    if target != COMPANION:
        return maintainer.release_info(ROOT, target, commit)
    names = [ZIP, ZIP + ".sig", "companion-release.json", "companion-release.json.sig"]
    tag = "companion-v" + COMPANION_VERSION
    notes = (
        f"[Windows 伴侣安装与验签](https://github.com/{maintainer.REPOSITORY}/blob/{commit}/docs/PCBACKUP_COMPANION.md) · "
        f"[本版源码](https://github.com/{maintainer.REPOSITORY}/tree/{tag})"
    )
    notes_file = ROOT / "docs" / "releases" / (tag + ".md")
    if notes_file.is_file():
        notes = notes_file.read_text(encoding="utf-8").strip() + "\n\n" + notes
    return tag, names, f"Windows PC Backup Companion {COMPANION_VERSION}", notes


def companion_url(tag: str) -> str:
    return f"https://github.com/{maintainer.REPOSITORY}/releases/download/{tag}/{ZIP}"


def verify_companion(directory: Path, tag: str, key: Path, mode: str) -> None:
    verify_companion_release(release_dir=directory, public_key=key)
    manifest = json.loads((directory / "companion-release.json").read_bytes())
    if (manifest["version"], manifest["signingMode"], manifest["downloadUrl"]) != (
            COMPANION_VERSION, mode, companion_url(tag)):
        raise ValueError("Windows companion version, signing mode or download URL differs from the release")


def assemble(args, commit: str, work: Path) -> None:
    tag, names, _, _ = release_info(args.target, commit)
    assets = args.output / "assets"
    assets.mkdir(parents=True)
    key = args.signing_key.resolve()
    if key.is_relative_to(ROOT) or key.is_relative_to(args.output.resolve()):
        raise ValueError("Keep the signing key outside the checkout and release directory")
    public_key = args.output / "signer.pub"
    pin = ensure_signing_key(key, public_key)
    if not args.rehearsal and pin != public_key_der_sha256(OFFICIAL):
        raise ValueError("The signing key does not match the release identity")
    mode = "ci-ephemeral-test-key" if args.rehearsal else "release-key"
    current = None
    if not args.rehearsal and args.target != COMPANION:
        head = publication.branch_head(maintainer.CATALOG_REF)
        if head:
            current = publication.export_index(head, work / "raw")
    # Reuse an uploaded signed set on a retry. ECDSA signatures can differ between builds.
    previous = None if args.rehearsal else maintainer.existing_release(tag)
    if args.target == "hub":
        names.extend(publication.retained_hub_assets(previous))
    uploaded = {a["name"] for a in (previous or {}).get("assets", []) if a["state"].lower() == "uploaded"}
    if previous and not previous["isDraft"] and uploaded != set(names):
        raise ValueError(f"Published release {tag} is immutable; seed a legacy Hub index separately or publish a new version")
    if uploaded == set(names):
        maintainer.output("gh", "release", "download", tag, "--repo", maintainer.REPOSITORY, "--dir", assets)
    elif args.target == "hub":
        build_bootstrap(commit, key, current, assets)
        (assets / publication.PUBLIC_KEY).unlink()
        if (ROOT / sdk.MIN_HUB_PATH).is_file():
            sdk.build_release(assets, ROOT, tag[1:], commit, key)
        # ECDSA signatures need not be byte-identical. Recheck the retained
        # files with the missing ones before the publication job resumes a draft.
        for name in sorted(uploaded.intersection(names)):
            maintainer.output("gh", "release", "download", tag, "--repo", maintainer.REPOSITORY,
                              "--pattern", name, "--dir", assets, "--clobber")
        publication.verify_bootstrap(assets, tag[1:], public_key)
        publication.prepare_stable_files(assets, tag[1:], key)
    elif args.target == COMPANION:
        if not args.companion_zip or args.companion_zip.name != ZIP:
            raise ValueError(f"Expected the Windows-tested {ZIP}")
        shutil.copyfile(args.companion_zip, work / ZIP)
        sign_companion_zip(work / ZIP, signing_key=key, signing_mode=mode, download_url=companion_url(tag))
        for name in names:
            shutil.move(work / name, assets / name)
    else:
        built = work / "plugin"
        build_plugin_release(args.target, tag, key, built, rclone_bin=args.rclone_bin, mibee_nvr_bin=args.mibee_nvr_bin)
        shutil.copyfile(built / names[0], assets / names[0])
    if {p.name for p in assets.iterdir()} != set(names):
        raise ValueError(f"Unexpected assets for {tag}")
    if args.target == COMPANION:
        verify_companion(assets, tag, public_key, mode)
    elif args.target == "hub":
        publication.verify_bootstrap(assets, tag[1:], public_key)
        publication.verify_stable_files(tag[1:], assets / publication.BOOTSTRAP, assets / publication.MANIFEST_NAME,
                                        assets / publication.SIGNATURE_NAME, public_key)
        if (ROOT / sdk.MIN_HUB_PATH).is_file():
            sdk.verify_release(assets, tag[1:], commit, (ROOT / sdk.MIN_HUB_PATH).read_text().strip(), public_key)
    else:
        asset = assets / names[0]
        entry, _ = entry_from_asset(asset, tag, public_key, maintainer.plugin_channel(ROOT, args.target))
        make_candidate(current=current, entry=entry, asset=asset, tag=tag, public_key=public_key,
                       signing_key=key, output=args.output / "catalog")
        verify_candidate(current=current, candidate=args.output / "catalog", asset=asset, tag=tag, public_key=public_key)
    print(f"Verified {tag} ({mode})")


def publish(target: str, commit: str, staged: Path, work: Path) -> None:
    tag, names, title, notes = release_info(target, commit)
    assets = staged / "assets"
    release = maintainer.existing_release(tag)
    if target == "hub":
        names.extend(publication.retained_hub_assets(release))
    if {p.name for p in assets.iterdir()} != set(names):
        raise ValueError(f"Unexpected assets for {tag}")
    public = bool(release and not release["isDraft"])
    candidate = ""
    if target == "hub":
        publication.verify_bootstrap(assets, tag[1:], OFFICIAL)
        publication.verify_stable_files(tag[1:], assets / publication.BOOTSTRAP, assets / publication.MANIFEST_NAME,
                                        assets / publication.SIGNATURE_NAME, OFFICIAL)
        if (ROOT / sdk.MIN_HUB_PATH).is_file():
            sdk.verify_release(assets, tag[1:], commit, (ROOT / sdk.MIN_HUB_PATH).read_text().strip(), OFFICIAL)
    elif target == COMPANION:
        verify_companion(assets, tag, OFFICIAL, "release-key")
    else:
        base = work / "catalog-checkout"
        parent = maintainer.catalog_checkout(maintainer.git(ROOT, "remote", "get-url", "origin"), base)
        # A competing local release may advance the catalog between jobs. Re-run from signing on the new base.
        verify_candidate(current=base if parent else None, candidate=staged / "catalog", asset=assets / names[0],
                         tag=tag, public_key=OFFICIAL)
        candidate = maintainer.push_candidate(base, staged / "catalog", tag, public)
    maintainer.ensure_source_tag(ROOT, tag, commit)
    existing_assets = (release or {}).get("assets", [])
    for item in existing_assets:
        name = item["name"]
        if (name not in names or item["state"].lower() != "uploaded"
                or item["digest"] != "sha256:" + sha256_digest(assets / name)):
            raise ValueError(f"Existing {tag} attachment differs from the signed run: {name}")
    if len(existing_assets) != len(names):
        maintainer.stage_assets(tag, commit, release, [assets / n for n in names], title, notes)
    if target == COMPANION:
        if not public:
            maintainer.output("gh", "release", "edit", tag, "--repo", maintainer.REPOSITORY, "--verify-tag",
                              "--draft=false", "--prerelease=false", "--latest=false")
        publication.confirm_public_assets(maintainer.REPOSITORY, tag, assets)
    elif candidate is not None:
        publication.publish(tag, candidate, maintainer.REPOSITORY, OFFICIAL, work)
    print(f"Published {tag}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    prepare = commands.add_parser("assemble")
    prepare.add_argument("--signing-key", type=Path, required=True)
    prepare.add_argument("--companion-zip", type=Path)
    prepare.add_argument("--rclone-bin", type=Path)
    prepare.add_argument("--mibee-nvr-bin", type=Path)
    prepare.add_argument("--rehearsal", action="store_true")
    post = commands.add_parser("publish")
    for cmd in (prepare, post):
        cmd.add_argument("--target", required=True, choices=["hub", COMPANION, *ALL_PLUGIN_IDS])
        cmd.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    commit = os.environ["GITHUB_SHA"]
    if os.environ["GITHUB_REPOSITORY"] != maintainer.REPOSITORY or maintainer.git(ROOT, "rev-parse", "HEAD") != commit:
        raise ValueError("The checkout does not match the selected release source")
    with tempfile.TemporaryDirectory() as tmp:
        if args.command == "assemble":
            assemble(args, commit, Path(tmp))
        else:
            publish(args.target, commit, args.output, Path(tmp))


if __name__ == "__main__":
    main()

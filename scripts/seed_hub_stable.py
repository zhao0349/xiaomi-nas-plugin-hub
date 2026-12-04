#!/usr/bin/env python3
"""Seed hub-stable from a previously published, signed Hub without changing its Release."""

import argparse
import json
from pathlib import Path
import shutil
import sys
import tempfile
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from hub.signing import ensure_signing_key, public_key_der_sha256, sha256_digest
from hub.version import parse_version
from scripts import publish_signed_release as publication
from scripts.publish_release import REPOSITORY

OFFICIAL = ROOT / ".github/release-signing.pub"


def read_public_bootstrap(tag: str, directory: Path) -> None:
    version = parse_version(tag.removeprefix("v"))
    if not tag.startswith("v") or publication.newest_public_hub(REPOSITORY) != version:
        raise ValueError("Select the newest existing public stable Hub tag")
    url = f"https://api.github.com/repos/{REPOSITORY}/releases/tags/{tag}"
    with urllib.request.urlopen(url, timeout=30) as response:
        info = json.load(response)
    if info["tag_name"] != tag or info["draft"] or info["prerelease"]:
        raise ValueError("Select a published stable Hub release")
    assets = {a["name"]: a for a in info["assets"]}
    if assets.keys() & set(publication.STABLE_FILES):
        raise ValueError("This Release already carries a stable manifest; retry its normal publication")
    for name in (publication.BOOTSTRAP, publication.BOOTSTRAP + ".sig", publication.PUBLIC_KEY):
        asset = assets[name]
        url = f"https://github.com/{REPOSITORY}/releases/download/{tag}/{name}"
        if asset["browser_download_url"] != url or asset["state"] != "uploaded":
            raise ValueError(f"Unexpected public asset metadata for {name}")
        path = directory / name
        with urllib.request.urlopen(url, timeout=60) as response, path.open("wb") as out:
            shutil.copyfileobj(response, out)
        if path.stat().st_size != asset["size"] or "sha256:" + sha256_digest(path) != asset["digest"]:
            raise ValueError(f"Public GitHub upload digest mismatch for {name}")
    publication.verify_bootstrap(directory, tag[1:], public_key_der_sha256(OFFICIAL))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    prepare = sub.add_parser("prepare", help="sign the metadata locally; no network writes")
    prepare.add_argument("--tag", required=True)
    prepare.add_argument("--signing-key", type=Path, required=True)
    prepare.add_argument("--output", type=Path, required=True)
    publish = sub.add_parser("publish", help="verify the public original and publish only the hub-stable branch")
    publish.add_argument("--tag", required=True)
    publish.add_argument("--input", type=Path, required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        read_public_bootstrap(args.tag, directory)
        if args.command == "prepare":
            if not args.signing_key.is_file() or args.signing_key.resolve().is_relative_to(args.output.resolve()):
                raise ValueError("Use the existing release key outside the public output directory")
            if ensure_signing_key(args.signing_key, directory / "signer.pem") != public_key_der_sha256(OFFICIAL):
                raise ValueError("The signing key differs from the official release key")
            publication.prepare_stable_files(directory, args.tag[1:], args.signing_key)
            pair = directory
        else:
            pair = args.input
        publication.verify_stable_files(args.tag[1:], directory / publication.BOOTSTRAP,
                                        pair / publication.MANIFEST_NAME, pair / publication.SIGNATURE_NAME, OFFICIAL)
        if args.command == "prepare":
            args.output.mkdir(parents=True, exist_ok=True)
            if any(args.output.iterdir()):
                raise ValueError("Select an empty output directory for the signed pair")
            for name in publication.STABLE_FILES:
                shutil.copyfile(pair / name, args.output / name)
        else:
            publication.promote_stable(pair, OFFICIAL, REPOSITORY, legacy_seed=True)
        print(f"Verified {args.tag} stable Hub metadata ({args.command})")


if __name__ == "__main__":
    main()

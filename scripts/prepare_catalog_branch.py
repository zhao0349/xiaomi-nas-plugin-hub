#!/usr/bin/env python3
"""Verify a published Release and stage only its signed index and PNG icons for raw GitHub."""

import argparse
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from hub.manifest import compare_semver, load_verified_catalog
from hub.signing import sha256_digest, verify_detached


def verify_catalog_update(current: Path, candidate: Path, key: Path) -> bool:
    old = load_verified_catalog(current, key)
    new = load_verified_catalog(candidate, key)
    if any(p.get("releaseTag", "").startswith("plugin-") for p in old["packages"]):
        return False  # Independent plugin releases now own this catalog.
    packages = {p["id"]: p for p in new["packages"]}
    if new["generatedAt"] < old["generatedAt"]:
        raise ValueError("A newer catalog has already been published")
    for previous in old["packages"]:
        entry = packages.get(previous["id"])
        if entry is None or compare_semver(entry["version"], previous["version"]) < 0:
            raise ValueError(f"Refusing to remove or downgrade {previous['id']}")
        if entry["version"] == previous["version"] and entry["sha256"] != previous["sha256"]:
            raise ValueError(f"Refusing to replace published plugin version {previous['id']} {previous['version']}")
    return True


def prepare_catalog_branch(release: Path, tag: str, output: Path) -> None:
    key = release / "repository-public.pem"
    catalog = load_verified_catalog(release, key)
    if not catalog["packages"]:
        raise ValueError("Empty published catalog")
    output.mkdir()
    (output / "icons").mkdir()
    for package in catalog["packages"]:
        plugin_id = package["id"]
        if package.get("releaseTag") != tag or package.get("icon") != f"icons/{plugin_id}.png":
            raise ValueError(f"Incorrect release tag or icon for {plugin_id}")
        asset = release / package["assetName"]
        if asset.stat().st_size != package["assetSize"]:
            raise ValueError(f"Incorrect release asset size for {plugin_id}")
        with tempfile.TemporaryDirectory() as temporary, zipfile.ZipFile(asset) as envelope:
            if sorted(envelope.namelist()) != ["package.sig", "package.zip"]:
                raise ValueError(f"Unexpected release asset contents for {plugin_id}")
            bundle = Path(temporary) / "package.zip"
            signature = Path(temporary) / "package.sig"
            for path in (bundle, signature):
                with envelope.open(path.name) as source, path.open("wb") as target:
                    shutil.copyfileobj(source, target)
            if sha256_digest(bundle) != package["sha256"]:
                raise ValueError(f"Incorrect bundle checksum for {plugin_id}")
            verify_detached(bundle, signature, key)
            icon = output / package["icon"]
            with zipfile.ZipFile(bundle) as archive, archive.open("icon") as source, icon.open("wb") as target:
                shutil.copyfileobj(source, target)
            if sha256_digest(icon) != package["iconSha256"]:
                raise ValueError(f"Incorrect icon checksum for {plugin_id}")
    for name in ("catalog.json", "catalog.json.sig"):
        shutil.copyfile(release / name, output / name)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", type=Path, required=True)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    prepare_catalog_branch(args.release, args.tag, args.output)

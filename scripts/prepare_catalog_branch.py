#!/usr/bin/env python3
"""Sign or verify a one-plugin update to the public market catalog."""

import argparse
import hashlib
import json
import shutil
import sys
import tempfile
import time
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from hub.manifest import (
    CATEGORY_LABELS, MAX_PACKAGE_BYTES, catalog_document, compare_semver, load_verified_catalog, validate_manifest,
)
from hub.signing import SignatureError, sha256_digest, sign_detached, verify_detached


def package_entry(manifest: dict, *, tag: str, asset_size: int, bundle_sha256: str,
                  icon_sha256: str, channel: str) -> dict:
    """Map the signed plugin identity and its published attachment to a catalog entry."""
    pid, version = manifest["id"], manifest["version"]
    ui_key = manifest["paths"]["uiKey"]
    frontend = manifest["registry"].get("frontend", {})
    bundle = f"bundles/{pid}-{version}.bundle.zip"
    category = manifest["category"]
    return {
        "id": pid, "name": manifest["name"], "version": version, "category": category,
        "categoryLabel": CATEGORY_LABELS[category], "summary": manifest["summary"],
        "pluginId": manifest["pluginId"], "port": manifest["port"], "uiKey": ui_key,
        "bundle": bundle, "signature": bundle + ".sig", "releaseTag": tag,
        "assetName": f"{pid}-{version}.mihub", "assetSize": asset_size, "sha256": bundle_sha256,
        "iconSha256": icon_sha256, "icon": f"icons/{pid}.png", "channel": channel,
        "navigation": {
            "entryPath": f"/plugin/__URL_USER_ID__/{ui_key}/",
            "sortid": frontend.get("sortid", manifest["pluginId"]), "urls": frontend.get("url", []),
        },
        **({"firstPartySocketBridge": manifest["firstPartySocketBridge"]} if "firstPartySocketBridge" in manifest else {}),
    }


def entry_from_asset(asset: Path, tag: str, public_key: Path, channel: str) -> tuple[dict, bytes]:
    """Recover a signed plugin's catalog entry and icon from its stored Release attachment."""
    size = asset.stat().st_size
    if not 0 < size <= MAX_PACKAGE_BYTES:
        raise ValueError("Invalid Release attachment size")
    with tempfile.TemporaryDirectory() as tmp, zipfile.ZipFile(asset) as envelope:
        if sorted(envelope.namelist()) != ["package.sig", "package.zip"]:
            raise ValueError("Unexpected .mihub contents")
        bundle = Path(tmp) / "package.zip"
        signature = Path(tmp) / "package.sig"
        for path, limit in ((bundle, MAX_PACKAGE_BYTES), (signature, 16384)):
            member = envelope.getinfo(path.name)
            if not 0 < member.file_size <= limit:
                raise ValueError(f"Invalid {path.name} size in .mihub")
            with envelope.open(member) as source, path.open("wb") as target:
                shutil.copyfileobj(source, target)
        verify_detached(bundle, signature, public_key)
        with zipfile.ZipFile(bundle) as archive:
            manifest = validate_manifest(json.loads(archive.read("manifest.json")))
            icon = archive.read("icon")
        if tag != f"plugin-{manifest['id']}-v{manifest['version']}":
            raise ValueError("Release tag differs from the signed plugin identity")
        entry = package_entry(manifest, tag=tag, asset_size=size, bundle_sha256=sha256_digest(bundle),
                              icon_sha256=hashlib.sha256(icon).hexdigest(), channel=channel)
        if asset.name != entry["assetName"]:
            raise ValueError("Release attachment name differs from the signed plugin identity")
        return entry, icon


def _verified_icon(entry: dict, asset: Path, tag: str, public_key: Path) -> bytes:
    actual, icon = entry_from_asset(asset, tag, public_key, entry["channel"])
    if entry != actual:
        raise ValueError("Catalog entry differs from the signed plugin package")
    return icon


def _read_index(directory: Path | None, public_key: Path) -> dict:
    if directory is None:
        return catalog_document([], 0)
    catalog = load_verified_catalog(directory, public_key)
    if type(catalog.get("generatedAt")) is not int:
        raise ValueError("Catalog is missing its generation timestamp")
    if {path.name for path in directory.iterdir()} - {".git", "catalog.json", "catalog.json.sig", "icons"}:
        raise ValueError("Unexpected files in public catalog")
    icons = directory / "icons"
    if icons.is_symlink() or not icons.is_dir():
        raise ValueError("Missing regular catalog icons directory")
    expected = {p["id"] + ".png" for p in catalog["packages"]}
    if {icon.name for icon in icons.iterdir()} != expected:
        raise ValueError("Catalog icons do not match the plugin list")
    for entry in catalog["packages"]:
        name = entry["id"] + ".png"
        path = icons / name
        if (entry["icon"] != "icons/" + name or path.is_symlink() or not path.is_file()
                or sha256_digest(path) != entry.get("iconSha256")):
            raise ValueError(f"Catalog icon does not match its signed digest: {name}")
    return catalog


def _with_plugin(previous: dict, entry: dict) -> dict:
    packages = list(previous["packages"])
    for i, old in enumerate(packages):
        if old["id"] != entry["id"]:
            continue
        if old == entry:
            return previous
        if compare_semver(entry["version"], old["version"]) <= 0:
            raise ValueError(f"An existing plugin can only be replaced by a newer version: {entry['id']}")
        packages[i] = entry
        break
    else:
        packages.append(entry)
    return {**previous, "packages": packages}


def verify_candidate(*, current: Path | None, candidate: Path, asset: Path, tag: str, public_key: Path) -> None:
    previous = _read_index(current, public_key)
    proposed = _read_index(candidate, public_key)
    released = [entry for entry in proposed["packages"] if entry.get("releaseTag") == tag]
    if len(released) != 1:
        raise ValueError("Expected exactly one plugin for the published release tag")
    entry = released[0]
    _verified_icon(entry, asset, tag, public_key)
    expected = _with_plugin(previous, entry)
    if expected is previous:
        if proposed != previous:
            raise ValueError("An idempotent release must preserve the current catalog")
    else:
        timestamp = proposed["generatedAt"]
        if timestamp < previous["generatedAt"] or proposed != {**expected, "generatedAt": timestamp}:
            raise ValueError("Candidate changes entries or catalog metadata outside the published plugin")


def make_candidate(*, current: Path | None, entry: dict, asset: Path, tag: str, public_key: Path,
                   signing_key: Path, output: Path) -> None:
    previous = _read_index(current, public_key)
    icon = _verified_icon(entry, asset, tag, public_key)
    proposed = _with_plugin(previous, entry)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        stage = Path(tmp) / "catalog"
        (stage / "icons").mkdir(parents=True)
        if current is not None:
            shutil.copytree(current / "icons", stage / "icons", dirs_exist_ok=True)
        if proposed is previous:
            for name in ("catalog.json", "catalog.json.sig"):
                shutil.copyfile(current / name, stage / name)
        else:
            proposed["generatedAt"] = max(int(time.time()), previous["generatedAt"] + 1)
            (stage / entry["icon"]).write_bytes(icon)
            payload = stage / "catalog.json"
            payload.write_bytes((json.dumps(proposed, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
            sign_detached(payload, signing_key, stage / "catalog.json.sig")
        _read_index(stage, public_key)
        if output.exists():
            output.rmdir()  # Reuse an empty output directory, preserving any existing files.
        stage.rename(output)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create", help="Sign the candidate catalog with the local release key")
    verify = commands.add_parser("verify", help="Verify a candidate against its parent and published asset")
    for cmd in (create, verify):
        cmd.add_argument("--current", type=Path, help="Previous raw catalog; omit for its first publication")
        cmd.add_argument("--asset", type=Path, required=True)
        cmd.add_argument("--tag", required=True)
        cmd.add_argument("--public-key", type=Path, required=True, help="Independent trusted public PEM key")
    create.add_argument("--entry", type=Path, required=True, help="Built plugin's package-entry.json")
    create.add_argument("--signing-key", type=Path, required=True)
    create.add_argument("--output", type=Path, required=True)
    verify.add_argument("--candidate", type=Path, required=True)
    args = parser.parse_args(argv)
    common = dict(current=args.current, asset=args.asset, tag=args.tag, public_key=args.public_key)
    try:
        if args.command == "create":
            make_candidate(entry=json.loads(args.entry.read_bytes()), signing_key=args.signing_key, output=args.output, **common)
        else:
            verify_candidate(candidate=args.candidate, **common)
    except (OSError, KeyError, ValueError, SignatureError, zipfile.BadZipFile) as exc:
        parser.exit(1, f"Catalog {args.command} failed: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

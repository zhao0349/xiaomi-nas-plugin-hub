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
from collections.abc import Mapping, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from hub.manifest import (
    CATEGORY_LABELS,
    DECLARATIVE_MANIFEST_KEYS,
    DEFAULT_GITHUB_MIRROR_PREFIXES,
    MANIFEST_FORMAT_COMPAT,
    MANIFEST_FORMAT_DECLARATIVE,
    MANIFEST_FORMATS,
    MAX_PACKAGE_BYTES,
    catalog_document,
    compare_semver,
    load_verified_catalog,
    validate_github_mirrors,
    validate_legacy_v16_manifest_keys,
    validate_manifest,
)
from hub.signing import SignatureError, public_key_der_sha256, sha256_digest, sign_detached, validated_bundle_entries, verify_detached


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
        **({"entry": manifest["entry"], "extension": manifest["extension"]} if "entry" in manifest else {}),
        **({"media": manifest["media"]} if "media" in manifest else {}),
        **({"dataVersion": manifest["dataVersion"]} if "dataVersion" in manifest else {}),
        **({"minDataVersion": manifest["minDataVersion"]} if "minDataVersion" in manifest else {}),
        **({"autoUpdate": False} if manifest.get("autoUpdate") is False else {}),
        **({"suppressUpdate": True} if manifest.get("suppressUpdate") is True else {}),
        **({"manifestFormat": MANIFEST_FORMAT_DECLARATIVE} if (DECLARATIVE_MANIFEST_KEYS & manifest.keys()) else {}),
    }


PLUGINS_RELEASE_TAG = "plugins"
DECLARATIVE_PLUGINS_RELEASE_TAG = "plugins-v2"


def entry_from_asset(asset: Path, tag: str | None, public_key: Path, channel: str | None,
                     *, external: bool = False, manifest_format: str = MANIFEST_FORMAT_COMPAT) -> tuple[dict, bytes]:
    """Recover a signed plugin's catalog entry and icon from its stored Release attachment."""
    if manifest_format not in MANIFEST_FORMATS:
        raise ValueError(f"Unsupported catalog manifest format: {manifest_format!r}")
    size = asset.stat().st_size
    if not 0 < size <= MAX_PACKAGE_BYTES:
        raise ValueError("Invalid Release attachment size")
    with tempfile.TemporaryDirectory() as tmp, zipfile.ZipFile(asset) as envelope:
        expected = ["package.sig", "package.zip"]
        if external and "signer.pem" in envelope.namelist():
            expected.append("signer.pem")
        if sorted(envelope.namelist()) != expected:
            raise ValueError("Unexpected .mihub contents")
        bundle = Path(tmp) / "package.zip"
        signature = Path(tmp) / "package.sig"
        members = [(bundle, MAX_PACKAGE_BYTES), (signature, 16384)]
        signer = Path(tmp) / "signer.pem"
        if "signer.pem" in expected:
            members.append((signer, 16384))
        for path, limit in members:
            member = envelope.getinfo(path.name)
            if not 0 < member.file_size <= limit:
                raise ValueError(f"Invalid {path.name} size in .mihub")
            with envelope.open(member) as source, path.open("wb") as target:
                shutil.copyfileobj(source, target)
        if signer.exists() and public_key_der_sha256(signer) != public_key_der_sha256(public_key):
            raise ValueError("Package signer differs from source public key")
        verify_detached(bundle, signature, public_key)
        with zipfile.ZipFile(bundle) as archive:
            if external:
                validated_bundle_entries(archive)
            manifest = validate_manifest(json.loads(archive.read("manifest.json")))
            if not external and manifest_format == MANIFEST_FORMAT_COMPAT:
                validate_legacy_v16_manifest_keys(manifest)
            icon = archive.read("icon")
        legacy_tag = f"plugin-{manifest['id']}-v{manifest['version']}"
        if external:
            if tag is not None and tag != legacy_tag:
                raise ValueError("Release tag differs from the signed plugin identity")
            resolved_tag = legacy_tag
        else:
            allowed_tags = (
                {DECLARATIVE_PLUGINS_RELEASE_TAG, PLUGINS_RELEASE_TAG, legacy_tag}
                if manifest_format == MANIFEST_FORMAT_DECLARATIVE
                else {PLUGINS_RELEASE_TAG, legacy_tag}
            )
            if tag is not None and tag not in allowed_tags:
                raise ValueError("Release tag differs from the signed plugin identity")
            resolved_tag = tag or legacy_tag
        entry = package_entry(manifest, tag=resolved_tag, asset_size=size, bundle_sha256=sha256_digest(bundle),
                              icon_sha256=hashlib.sha256(icon).hexdigest(),
                              channel=channel or ("candidate" if "-" in manifest["version"] else "stable"))
        if asset.name != entry["assetName"]:
            raise ValueError("Release attachment name differs from the signed plugin identity")
        return entry, icon


_POLICY_FIELDS = ("autoUpdate", "suppressUpdate")


def _strip_policy(entry: dict) -> dict:
    return {k: v for k, v in entry.items() if k not in _POLICY_FIELDS}


def _verified_icon(
    entry: dict,
    asset: Path,
    tag: str,
    public_key: Path,
    *,
    manifest_format: str = MANIFEST_FORMAT_COMPAT,
) -> bytes:
    for field in _POLICY_FIELDS:
        if field in entry and type(entry[field]) is not bool:
            raise ValueError(f"Catalog entry {field} must be a boolean")
    actual, icon = entry_from_asset(asset, tag, public_key, entry["channel"], manifest_format=manifest_format)
    if _strip_policy(entry) != _strip_policy(actual):
        raise ValueError("Catalog entry differs from the signed plugin package")
    return icon


def _read_index(
    directory: Path | None,
    public_key: Path,
    *,
    manifest_format: str = MANIFEST_FORMAT_COMPAT,
) -> dict:
    if manifest_format not in MANIFEST_FORMATS:
        raise ValueError(f"Unsupported catalog manifest format: {manifest_format!r}")
    if directory is None:
        return catalog_document(
            [],
            0,
            github_mirrors=DEFAULT_GITHUB_MIRROR_PREFIXES,
            manifest_format=manifest_format,
        )
    catalog = load_verified_catalog(directory, public_key)
    actual_format = catalog.get("manifestFormat") or MANIFEST_FORMAT_COMPAT
    if actual_format != manifest_format:
        raise ValueError(
            f"Catalog manifestFormat mismatch: expected {manifest_format!r}, got {actual_format!r}"
        )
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
        if old["version"] == entry["version"] and _strip_policy(old) == _strip_policy(entry):
            packages[i] = entry
            break
        if compare_semver(entry["version"], old["version"]) <= 0:
            raise ValueError(f"An existing plugin can only be replaced by a newer version: {entry['id']}")
        packages[i] = entry
        break
    else:
        packages.append(entry)
    return {**previous, "packages": packages}


def verify_batch_assets(
    *,
    candidate: Path,
    assets: Sequence[Path],
    tag: str | Mapping[str, str],
    public_key: Path,
    manifest_format: str = MANIFEST_FORMAT_COMPAT,
) -> list[dict]:
    """Verify supplied signed plugin assets against a candidate catalog and return their entries."""
    if not assets:
        raise ValueError("Expected at least one plugin asset for candidate verification")
    proposed = _read_index(candidate, public_key, manifest_format=manifest_format)
    proposed_by_id = {entry["id"]: entry for entry in proposed["packages"]}
    seen_ids: set[str] = set()
    verified_entries: list[dict] = []
    for asset in assets:
        if isinstance(tag, Mapping):
            prelim, _ = entry_from_asset(asset, None, public_key, None, manifest_format=manifest_format)
            pid = prelim["id"]
            if pid not in tag:
                raise ValueError(f"Missing expected release tag for plugin {pid}")
            expected_tag = tag[pid]
            entry_from_asset(asset, expected_tag, public_key, None, manifest_format=manifest_format)
        else:
            expected_tag = tag
            recovered, _ = entry_from_asset(asset, expected_tag, public_key, None, manifest_format=manifest_format)
            pid = recovered["id"]
        if pid in seen_ids:
            raise ValueError(f"Duplicate plugin asset in batch candidate: {pid}")
        seen_ids.add(pid)
        entry = proposed_by_id.get(pid)
        if entry is None or entry.get("releaseTag") != expected_tag:
            raise ValueError("Expected exactly one plugin for the published release tag")
        _verified_icon(entry, asset, expected_tag, public_key, manifest_format=manifest_format)
        verified_entries.append(entry)
    if isinstance(tag, Mapping) and seen_ids != set(tag):
        raise ValueError("Verified plugin assets do not match the expected plugin set")
    return verified_entries


def verify_batch_candidate(
    *,
    current: Path | None,
    candidate: Path,
    assets: Sequence[Path],
    tag: str | Mapping[str, str],
    public_key: Path,
    manifest_format: str = MANIFEST_FORMAT_COMPAT,
    github_mirrors: Sequence[str] | None = None,
) -> None:
    """Verify that a catalog candidate updates only the supplied signed plugin assets (and optional githubMirrors)."""
    previous = _read_index(current, public_key, manifest_format=manifest_format)
    proposed = _read_index(candidate, public_key, manifest_format=manifest_format)
    verified_entries = verify_batch_assets(
        candidate=candidate,
        assets=assets,
        tag=tag,
        public_key=public_key,
        manifest_format=manifest_format,
    )
    expected = previous
    for entry in verified_entries:
        expected = _with_plugin(expected, entry)
    if github_mirrors is not None:
        validated_mirrors = validate_github_mirrors(github_mirrors)
        if expected.get("githubMirrors") != validated_mirrors:
            expected = {**expected, "githubMirrors": validated_mirrors}
    if expected is previous:
        if proposed != previous:
            raise ValueError("An idempotent release must preserve the current catalog")
    else:
        timestamp = proposed["generatedAt"]
        if timestamp < previous["generatedAt"] or proposed != {**expected, "generatedAt": timestamp}:
            raise ValueError("Candidate changes entries or catalog metadata outside the published plugin")


def make_batch_candidate(
    *,
    current: Path | None,
    items: Sequence[tuple[dict, Path]],
    tag: str | Mapping[str, str],
    public_key: Path,
    signing_key: Path,
    output: Path,
    manifest_format: str = MANIFEST_FORMAT_COMPAT,
    github_mirrors: Sequence[str] | None = None,
) -> None:
    """Sign a catalog candidate incorporating one or more plugin assets in a single commit."""
    if not items:
        raise ValueError("Expected at least one plugin item for candidate generation")
    previous = _read_index(current, public_key, manifest_format=manifest_format)
    proposed = previous
    icons_to_write: list[tuple[str, bytes]] = []
    seen_ids: set[str] = set()
    for entry, asset in items:
        pid = entry["id"]
        if pid in seen_ids:
            raise ValueError(f"Duplicate plugin item in batch candidate: {pid}")
        seen_ids.add(pid)
        if isinstance(tag, Mapping):
            if pid not in tag:
                raise ValueError(f"Missing expected release tag for plugin {pid}")
            expected_tag = tag[pid]
        else:
            expected_tag = tag
        if entry.get("releaseTag") != expected_tag:
            raise ValueError(f"Catalog entry releaseTag differs from expected tag for {pid}")
        icon = _verified_icon(entry, asset, expected_tag, public_key, manifest_format=manifest_format)
        updated = _with_plugin(proposed, entry)
        if updated is not proposed:
            proposed = updated
            icons_to_write.append((entry["icon"], icon))
    if github_mirrors is not None:
        validated_mirrors = validate_github_mirrors(github_mirrors)
        if proposed.get("githubMirrors") != validated_mirrors:
            proposed = {**proposed, "githubMirrors": validated_mirrors}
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
            for rel_icon, icon_bytes in icons_to_write:
                (stage / rel_icon).write_bytes(icon_bytes)
            payload = stage / "catalog.json"
            payload.write_bytes((json.dumps(proposed, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
            sign_detached(payload, signing_key, stage / "catalog.json.sig")
        _read_index(stage, public_key, manifest_format=manifest_format)
        if output.exists():
            output.rmdir()  # Reuse an empty output directory, preserving any existing files.
        stage.rename(output)


def verify_candidate(*, current: Path | None, candidate: Path, asset: Path, tag: str, public_key: Path) -> None:
    verify_batch_candidate(current=current, candidate=candidate, assets=[asset], tag=tag, public_key=public_key)


def make_candidate(*, current: Path | None, entry: dict, asset: Path, tag: str, public_key: Path,
                   signing_key: Path, output: Path) -> None:
    make_batch_candidate(
        current=current,
        items=[(entry, asset)],
        tag=tag,
        public_key=public_key,
        signing_key=signing_key,
        output=output,
    )


def verify_mirrors_candidate(
    *,
    current: Path,
    candidate: Path,
    expected_mirrors: Sequence[str],
    public_key: Path,
    manifest_format: str = MANIFEST_FORMAT_COMPAT,
) -> None:
    """Verify that a catalog update changes only githubMirrors (and generatedAt) with identical plugins/icons."""
    mirrors = validate_github_mirrors(expected_mirrors)
    previous = _read_index(current, public_key, manifest_format=manifest_format)
    proposed = _read_index(candidate, public_key, manifest_format=manifest_format)
    if previous.get("githubMirrors") == mirrors:
        if proposed != previous:
            raise ValueError("An idempotent mirror update must preserve the current catalog")
        return
    timestamp = proposed["generatedAt"]
    expected = {**previous, "githubMirrors": mirrors, "generatedAt": timestamp}
    if timestamp < previous["generatedAt"] or proposed != expected:
        raise ValueError("Candidate changes entries or catalog metadata outside githubMirrors")


def make_mirrors_candidate(
    *,
    current: Path,
    github_mirrors: Sequence[str],
    public_key: Path,
    signing_key: Path,
    output: Path,
    manifest_format: str = MANIFEST_FORMAT_COMPAT,
) -> dict:
    """Re-sign the current catalog with an updated githubMirrors prefix list."""
    mirrors = validate_github_mirrors(github_mirrors)
    previous = _read_index(current, public_key, manifest_format=manifest_format)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        stage = Path(tmp) / "catalog"
        (stage / "icons").mkdir(parents=True)
        shutil.copytree(current / "icons", stage / "icons", dirs_exist_ok=True)
        if previous.get("githubMirrors") == mirrors:
            for name in ("catalog.json", "catalog.json.sig"):
                shutil.copyfile(current / name, stage / name)
            proposed = previous
        else:
            proposed = {
                **previous,
                "githubMirrors": mirrors,
                "generatedAt": max(int(time.time()), previous["generatedAt"] + 1),
            }
            payload = stage / "catalog.json"
            payload.write_bytes((json.dumps(proposed, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
            sign_detached(payload, signing_key, stage / "catalog.json.sig")
        _read_index(stage, public_key, manifest_format=manifest_format)
        if output.exists():
            output.rmdir()
        stage.rename(output)
        return proposed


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

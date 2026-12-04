#!/usr/bin/env python3
"""Build the signed NAS bootstrap archive from a release commit."""

from __future__ import annotations

import argparse
import gzip
import io
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from hub.manifest import copy_catalog_index, verify_signed_catalog_dir
from hub.signing import SignatureError, ensure_signing_key, find_openssl, sign_detached, verify_detached
from scripts.prepare_catalog_branch import prepare_catalog_branch

ARCHIVE_NAME = "xmhub-bootstrap.tar.gz"
SIGNATURE_NAME = ARCHIVE_NAME + ".sig"
PUBLIC_KEY_NAME = "repository-public.pem"
BOOTSTRAP_PATHS = ("LICENSE", "COPYING.md", "hub", "scripts/deploy.sh", "adapters/hub-store", "adapters/hub-restore")
PIN_PATH = "hub/official-release-key.sha256"


def build_archive(source_tar: Path, catalog: Path, output: Path, fingerprint: str) -> None:
    if (catalog / "bundles").exists():
        raise ValueError("The Hub bootstrap requires a metadata-only catalog")
    with tarfile.open(source_tar, "r:") as source:
        try:
            pin = source.getmember(PIN_PATH)
        except KeyError as exc:
            raise ValueError(f"The selected commit lacks the release fingerprint template {PIN_PATH}") from exc
        if not pin.isfile():
            raise ValueError(f"Expected a regular file at {PIN_PATH}")
        with source.extractfile(pin) as data:
            recorded = data.read().strip().lower()
        fingerprint_bytes = fingerprint.encode("ascii")
        if recorded and recorded != fingerprint_bytes:
            raise ValueError("The selected commit pins a different official release key")

        with output.open("wb") as raw, gzip.GzipFile(filename="", fileobj=raw, mode="wb", mtime=0) as compressed:
            with tarfile.open(fileobj=compressed, mode="w|") as archive:
                for member in source:
                    if member.name == "hub/services" or member.name.startswith("hub/services/"):
                        continue
                    if member.name == PIN_PATH:
                        content = fingerprint_bytes + b"\n"
                        member.size = len(content)
                        archive.addfile(member, io.BytesIO(content))
                    elif member.isfile():
                        with source.extractfile(member) as data:
                            archive.addfile(member, data)
                    elif member.isdir():
                        archive.addfile(member)
                    else:
                        raise ValueError(f"Unexpected bootstrap archive entry: {member.name}")
                for path in sorted(catalog.rglob("*")):
                    if not path.is_file() or path == catalog / "verification.json":
                        continue
                    info = tarfile.TarInfo("catalog/" + path.relative_to(catalog).as_posix())
                    info.size = path.stat().st_size
                    info.mtime = pin.mtime
                    with path.open("rb") as data:
                        archive.addfile(info, data)


def build_bootstrap(ref: str, signing_key: Path, catalog_dir: Path, output: Path) -> tuple[str, str]:
    signing_key = signing_key.resolve()
    if catalog_dir.is_symlink() or not catalog_dir.is_dir():
        raise ValueError("The signed catalog must be a regular directory")
    catalog_dir = catalog_dir.resolve()
    if output.is_symlink():
        raise ValueError("The bootstrap output directory must not be a symlink")
    output = output.resolve()
    if any(signing_key.is_relative_to(path) for path in (REPO_ROOT, catalog_dir, output)):
        raise ValueError("Keep the signing private key outside the repository, catalog and bootstrap output")
    if output.is_relative_to(catalog_dir) or catalog_dir.is_relative_to(output):
        raise ValueError("Catalog and bootstrap output directories must be separate")
    if output.exists() and (not output.is_dir() or any(output.iterdir())):
        raise ValueError("Use a new or empty bootstrap output directory")
    commit = subprocess.check_output(
        ["git", "rev-parse", "--verify", "--end-of-options", ref + "^{commit}"], cwd=REPO_ROOT, text=True
    ).strip()

    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".xmhub-bootstrap-", dir=output.parent) as tmp:
        work = Path(tmp)
        stage = work / "release"
        stage.mkdir()
        public_key = stage / PUBLIC_KEY_NAME
        fingerprint = ensure_signing_key(signing_key, public_key)
        parameters = subprocess.check_output(
            [find_openssl(), "ec", "-pubin", "-in", str(public_key), "-text", "-noout"],
            stderr=subprocess.PIPE,
        )
        if b"ASN1 OID: prime256v1" not in parameters.splitlines():
            raise ValueError("Bootstrap signing requires an ECDSA P-256 key")

        catalog = work / "catalog"
        copy_catalog_index(catalog_dir, catalog)
        verified = verify_signed_catalog_dir(catalog, public_key)
        source_tar = work / "source.tar"
        subprocess.run(
            ["git", "-c", "core.autocrlf=false", "-c", "tar.umask=0022", "archive",
             "--format=tar", "-o", str(source_tar), commit, "--", *BOOTSTRAP_PATHS],
            cwd=REPO_ROOT, check=True,
        )
        archive = stage / ARCHIVE_NAME
        build_archive(source_tar, catalog, archive, fingerprint)
        signature = stage / SIGNATURE_NAME
        sign_detached(archive, signing_key, signature)
        verify_detached(archive, signature, public_key)
        for filename in ("catalog.json", "catalog.json.sig"):
            shutil.copyfile(catalog / filename, stage / filename)
        packages = verified["packages"]
        for package in packages:
            if "assetName" not in package:
                raise ValueError("Rebuild the release catalog with build_catalog.py to generate .mihub attachments")
            shutil.copyfile(catalog_dir / "bundles" / package["assetName"], stage / package["assetName"])
        prepare_catalog_branch(stage, packages[0]["releaseTag"], work / "verified-public-index")

        if output.exists():
            output.rmdir()
        stage.rename(output)
    return commit, fingerprint


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ref", default="HEAD", help="Release commit, tag, or branch (default: HEAD)")
    parser.add_argument("--signing-key", type=Path, required=True, help="Existing external P-256 private PEM key")
    parser.add_argument("--catalog-dir", type=Path, required=True, help="Signed catalog built for this release commit")
    parser.add_argument("--output", type=Path, required=True, help="New or empty directory for bootstrap files")
    args = parser.parse_args(argv)
    try:
        commit, fingerprint = build_bootstrap(args.ref, args.signing_key, args.catalog_dir, args.output)
    except (OSError, ValueError, SignatureError, subprocess.CalledProcessError, tarfile.TarError) as exc:
        parser.exit(1, f"Bootstrap build failed: {exc}\n")
    print(f"commit={commit} public-key sha256={fingerprint}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

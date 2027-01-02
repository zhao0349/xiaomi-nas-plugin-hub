#!/usr/bin/env python3
"""Build the signed NAS bootstrap archive from a release commit."""

from __future__ import annotations

import argparse
import gzip
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from hub.manifest import catalog_document, load_verified_catalog, verify_signed_catalog_dir
from hub.mirror_transport import DEFAULT_GITHUB_MIRROR_PREFIXES
from hub.signing import SignatureError, ensure_signing_key, require_p256_public_key, sha256_digest, sign_detached, verify_detached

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
                    if (
                        member.name == "shared/plugin_families"
                        or member.name.startswith("shared/plugin_families/")
                    ):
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


def _stage_bootstrap_index(source: Path | None, staged: Path, signing_key: Path, public_key: Path, fingerprint: str) -> None:
    staged.mkdir()
    if source is None:
        initial = catalog_document([], 0, github_mirrors=DEFAULT_GITHUB_MIRROR_PREFIXES)
        (staged / "catalog.json").write_text(json.dumps(initial, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        sign_detached(staged / "catalog.json", signing_key, staged / "catalog.json.sig")
    else:
        for name in ("catalog.json", "catalog.json.sig"):
            shutil.copyfile(source / name, staged / name, follow_symlinks=False)
        catalog = load_verified_catalog(staged, public_key)
        if (source / "icons").is_symlink():
            raise ValueError("Refusing a symlinked catalog icons directory")
        if catalog["packages"]:
            (staged / "icons").mkdir()
        for entry in catalog["packages"]:
            icon = f"icons/{entry['id']}.png"
            if entry.get("icon") != icon or not entry.get("iconSha256"):
                raise ValueError(f"Missing signed catalog icon metadata for {entry['id']}")
            shutil.copyfile(source / icon, staged / icon, follow_symlinks=False)
            if (staged / icon).is_symlink():
                raise ValueError(f"Refusing symlinked catalog icon {icon}")

    shutil.copyfile(public_key, staged / PUBLIC_KEY_NAME)
    (staged / "repository-public.sha256").write_text(fingerprint + "\n", encoding="ascii")
    sums = [
        f"{sha256_digest(path)}  {path.relative_to(staged).as_posix()}\n"
        for path in sorted(staged.rglob("*")) if path.is_file()
    ]
    (staged / "SHA256SUMS.txt").write_text("".join(sums), encoding="ascii")
    verify_signed_catalog_dir(staged, public_key)


def external_signing_key(path: Path, *protected: Path) -> Path:
    # Reject both the stored path and its destination: a link inside build inputs
    # is still an accidental key reference that does not belong in a release.
    resolved = path.resolve()
    if any(key.is_relative_to(parent.resolve()) for key in (resolved, Path(os.path.abspath(path))) for parent in protected):
        raise ValueError("Keep the signing private key outside the repository, catalog and output")
    return resolved


def build_bootstrap(ref: str, signing_key: Path, catalog_dir: Path | None, output: Path) -> tuple[str, str]:
    if output.is_symlink():
        raise ValueError("The bootstrap output directory must not be a symlink")
    output = output.resolve()
    signing_key = external_signing_key(signing_key, REPO_ROOT, output, *((catalog_dir,) if catalog_dir is not None else ()))
    if catalog_dir is not None:
        if catalog_dir.is_symlink() or not catalog_dir.is_dir():
            raise ValueError("The signed catalog must be a regular directory")
        catalog_dir = catalog_dir.resolve()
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
        require_p256_public_key(public_key)

        catalog = work / "catalog"
        _stage_bootstrap_index(catalog_dir, catalog, signing_key, public_key, fingerprint)
        source_tar = work / "source.tar"
        subprocess.run(
            ["git", "-c", "core.autocrlf=false", "-c", "tar.umask=0022", "archive",
             "--format=tar", "-o", str(source_tar), commit, "--", *BOOTSTRAP_PATHS],
            cwd=REPO_ROOT, check=True,
        )
        archive = stage / ARCHIVE_NAME
        build_archive(source_tar, catalog, archive, fingerprint)
        from scripts.verify_release import verify_public_member
        with tarfile.open(archive, "r:gz") as final:
            for member in final:
                if member.isfile():
                    with final.extractfile(member) as data:
                        verify_public_member(member.name, data.read())
        signature = stage / SIGNATURE_NAME
        sign_detached(archive, signing_key, signature)
        verify_detached(archive, signature, public_key)

        if output.exists():
            output.rmdir()
        stage.rename(output)
    return commit, fingerprint


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ref", default="HEAD", help="Release commit, tag, or branch (default: HEAD)")
    parser.add_argument("--signing-key", type=Path, required=True, help="Existing external P-256 private PEM key")
    parser.add_argument("--catalog-dir", type=Path, help="Signed catalog.json, catalog.json.sig and icons from the catalog branch. Omit for the first Hub release with an empty initial index.")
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

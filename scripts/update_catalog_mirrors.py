#!/usr/bin/env python3
"""Prepare and publish a signed githubMirrors hot-update to the catalog branch."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from collections.abc import Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from hub.mirror_transport import parse_github_mirrors_input, validate_github_mirrors
from hub.signing import ensure_signing_key, public_key_der_sha256
from scripts import publish_signed_release as publication
from scripts.prepare_catalog_branch import _read_index, make_mirrors_candidate, verify_mirrors_candidate

OFFICIAL = ROOT / ".github/release-signing.pub"
CATALOG_REF = publication.CATALOG_REF


def _git(repo_dir: Path, *args: str, input_bytes: bytes | None = None) -> bytes:
    return subprocess.check_output(["git", "-C", str(repo_dir), *args], input=input_bytes)


def _branch_head(repo_dir: Path, ref: str) -> str | None:
    listed = _git(repo_dir, "ls-remote", "--refs", "origin", ref).decode("utf-8", errors="replace").strip()
    if not listed:
        return None
    _git(repo_dir, "fetch", "--no-tags", "origin", ref)
    return _git(repo_dir, "rev-parse", "FETCH_HEAD^{commit}").decode("ascii").strip()


def _export_index(repo_dir: Path, commit: str, destination: Path) -> Path:
    destination.mkdir(parents=True, exist_ok=True)
    (destination / "icons").mkdir(exist_ok=True)
    for line in _git(repo_dir, "ls-tree", "-r", commit).decode("utf-8").splitlines():
        metadata, name = line.split("\t", 1)
        mode, kind, oid = metadata.split()
        if (
            mode != "100644"
            or kind != "blob"
            or (name not in ("catalog.json", "catalog.json.sig") and not name.startswith("icons/"))
        ):
            raise ValueError(f"Unexpected catalog entry: {name}")
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(_git(repo_dir, "cat-file", "blob", oid))
    return destination


def _commit_catalog_directory(repo_dir: Path, directory: Path, parent: str, message: str) -> str:
    with tempfile.TemporaryDirectory(prefix="xmhub-mirror-idx-") as tmp:
        index_file = Path(tmp) / "index"
        env = os.environ.copy()
        env["GIT_INDEX_FILE"] = str(index_file)
        subprocess.run(["git", "-C", str(repo_dir), "read-tree", "--empty"], env=env, check=True)
        entries = bytearray()
        for item in sorted(p for p in directory.rglob("*") if p.is_file()):
            if item.is_symlink():
                raise ValueError(f"Refusing symlink in catalog candidate: {item}")
            rel = item.relative_to(directory).as_posix()
            blob = subprocess.check_output(
                ["git", "-C", str(repo_dir), "hash-object", "-w", "--stdin"],
                input=item.read_bytes(),
                env=env,
            ).strip()
            entries.extend(b"100644 blob " + blob + b"\t" + rel.encode("utf-8") + b"\0")
        subprocess.run(
            ["git", "-C", str(repo_dir), "update-index", "-z", "--index-info"],
            input=bytes(entries),
            env=env,
            check=True,
        )
        tree = subprocess.check_output(["git", "-C", str(repo_dir), "write-tree"], env=env).decode("ascii").strip()
        return subprocess.check_output(
            [
                "git",
                "-C",
                str(repo_dir),
                "-c",
                "user.name=Plugin Hub Releases",
                "-c",
                "user.email=release@users.noreply.github.com",
                "-c",
                "commit.gpgSign=false",
                "commit-tree",
                tree,
                "-p",
                parent,
                "-m",
                message,
            ],
            env=env,
        ).decode("ascii").strip()


def prepare_mirrors_update(
    *,
    mirrors: Sequence[str],
    signing_key: Path,
    output: Path,
    repo_dir: Path = ROOT,
    public_key: Path = OFFICIAL,
    allow_custom_key: bool = False,
) -> dict:
    validated = validate_github_mirrors(mirrors)
    signing_key = signing_key.resolve()
    output_resolved = output.resolve()
    if signing_key.is_relative_to(repo_dir.resolve()) or signing_key.is_relative_to(output_resolved):
        raise ValueError("Keep the signing key outside the repository and output directory")
    if not allow_custom_key and public_key_der_sha256(public_key) != public_key_der_sha256(OFFICIAL):
        raise ValueError("Public key does not match official release key")
    if output.exists() and (not output.is_dir() or any(output.iterdir())):
        raise ValueError("Select a new or empty output directory")

    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        signer_pub = work / "signer.pub"
        if ensure_signing_key(signing_key, signer_pub) != public_key_der_sha256(public_key):
            raise ValueError("The signing key does not match the release public key")
        head = _branch_head(repo_dir, CATALOG_REF)
        if not head:
            raise ValueError("Catalog branch does not exist yet; publish a plugin release first")
        current = _export_index(repo_dir, head, work / "current")
        candidate_dir = output / "catalog"
        proposed = make_mirrors_candidate(
            current=current,
            github_mirrors=validated,
            public_key=public_key,
            signing_key=signing_key,
            output=candidate_dir,
        )
        verify_mirrors_candidate(
            current=current,
            candidate=candidate_dir,
            expected_mirrors=validated,
            public_key=public_key,
        )
        (output / "base.txt").write_text(head + "\n", encoding="ascii")
        (output / "mirrors.json").write_text(json.dumps(validated) + "\n", encoding="utf-8")
        return proposed


def publish_mirrors_update(
    *,
    mirrors: Sequence[str],
    input_dir: Path,
    repo_dir: Path = ROOT,
    public_key: Path = OFFICIAL,
) -> bool:
    validated = validate_github_mirrors(mirrors)
    base = (input_dir / "base.txt").read_text(encoding="ascii").strip()
    staged_mirrors = json.loads((input_dir / "mirrors.json").read_text(encoding="utf-8"))
    if staged_mirrors != validated:
        raise ValueError("Requested githubMirrors differ from the staged signed artifact")
    candidate_dir = input_dir / "catalog"

    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        current_head = _branch_head(repo_dir, CATALOG_REF)
        if not current_head:
            raise ValueError("Catalog branch does not exist")
        current_dir = _export_index(repo_dir, current_head, work / "current")
        if current_head != base:
            current_doc = _read_index(current_dir, public_key)
            if current_doc.get("githubMirrors") == validated:
                print("Catalog githubMirrors already updated to requested list")
                return False
            raise RuntimeError("CATALOG_BASE_CHANGED: catalog advanced; re-run update-catalog-mirrors workflow")

        verify_mirrors_candidate(
            current=current_dir,
            candidate=candidate_dir,
            expected_mirrors=validated,
            public_key=public_key,
        )
        if _read_index(current_dir, public_key) == _read_index(candidate_dir, public_key):
            print("Catalog githubMirrors already matches requested list")
            return False

        commit = _commit_catalog_directory(
            repo_dir,
            candidate_dir,
            base,
            f"Update catalog githubMirrors ({len(validated)} mirror(s))",
        )
        push = subprocess.run(
            ["git", "-C", str(repo_dir), "push", f"--force-with-lease={CATALOG_REF}:{base}", "origin", f"{commit}:{CATALOG_REF}"],
            capture_output=True,
            text=True,
        )
        if push.returncode:
            actual = _branch_head(repo_dir, CATALOG_REF)
            if actual == base:
                push.check_returncode()
            if actual is not None:
                actual_doc = _read_index(_export_index(repo_dir, actual, work / "raced"), public_key)
                if actual_doc.get("githubMirrors") == validated:
                    print("Catalog githubMirrors already updated concurrently")
                    return False
            raise RuntimeError("CATALOG_BASE_CHANGED: catalog advanced; re-run update-catalog-mirrors workflow")
        print(f"Updated catalog githubMirrors to {validated} ({commit})")
        return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    prepare = sub.add_parser("prepare", help="sign updated catalog.json without pushing")
    prepare.add_argument("--mirrors", default="", help="Comma/space-separated HTTPS prefixes (0..3)")
    prepare.add_argument("--signing-key", type=Path, required=True)
    prepare.add_argument("--output", type=Path, required=True)
    prepare.add_argument("--public-key", type=Path, default=OFFICIAL)
    prepare.add_argument("--allow-custom-key", action="store_true")
    prepare.add_argument("--repo", type=Path, default=ROOT)

    publish = sub.add_parser("publish", help="verify and fast-forward catalog branch")
    publish.add_argument("--mirrors", default="", help="Comma/space-separated HTTPS prefixes (0..3)")
    publish.add_argument("--input", type=Path, required=True)
    publish.add_argument("--public-key", type=Path, default=OFFICIAL)
    publish.add_argument("--repo", type=Path, default=ROOT)

    args = parser.parse_args(argv)
    mirrors = parse_github_mirrors_input(args.mirrors)
    if args.command == "prepare":
        prepare_mirrors_update(
            mirrors=mirrors,
            signing_key=args.signing_key,
            output=args.output,
            repo_dir=args.repo,
            public_key=args.public_key,
            allow_custom_key=args.allow_custom_key,
        )
    else:
        publish_mirrors_update(
            mirrors=mirrors,
            input_dir=args.input,
            repo_dir=args.repo,
            public_key=args.public_key,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

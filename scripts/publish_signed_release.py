#!/usr/bin/env python3
"""Shared verification and fast-forward branch promotion helpers for signed releases."""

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

from hub.manifest import MANIFEST_FORMAT_COMPAT
from hub.signing import SignatureError, public_key_der_sha256, sha256_digest, sign_detached, verify_detached
from hub.stable_release import (
    FIELDS as STABLE_CORE_FIELDS,
    MANIFEST_NAME,
    SIGNATURE_NAME,
    build_stable_release,
    parse_stable_release,
)
from hub.version import parse_version
from scripts.prepare_catalog_branch import _read_index

REPOSITORY = "zhao0349/xiaomi-nas-plugin-hub"
BOOTSTRAP = "xmhub-bootstrap.tar.gz"
PUBLIC_KEY = "repository-public.pem"
CATALOG_REF = "refs/heads/catalog"
DECLARATIVE_CATALOG_REF = "refs/heads/catalog-v2"
STABLE_REF = "refs/heads/hub-stable"
STABLE_FILES = (MANIFEST_NAME, SIGNATURE_NAME)
SHA_RE = re.compile(r"[0-9a-f]{40}")


def command(*args: str, cwd: Path | None = None) -> str:
    return subprocess.check_output(args, cwd=cwd, text=True, encoding="utf-8").strip()


def fetch_ref(name: str, *, cwd: Path | None = None) -> str:
    command("git", "fetch", "--no-tags", "origin", name, cwd=cwd)
    return command("git", "rev-parse", "FETCH_HEAD^{commit}", cwd=cwd)


def branch_head(ref: str, *, cwd: Path | None = None) -> str | None:
    if not command("git", "ls-remote", "--refs", "origin", ref, cwd=cwd):
        return None
    return fetch_ref(ref, cwd=cwd)


def export_index(commit: str, destination: Path, *, cwd: Path | None = None) -> Path:
    destination.mkdir(parents=True, exist_ok=True)
    (destination / "icons").mkdir(exist_ok=True)
    for line in command("git", "ls-tree", "-r", commit, cwd=cwd).splitlines():
        metadata, name = line.split("\t", 1)
        mode, kind, oid = metadata.split()
        if (mode != "100644" or kind != "blob" or
                name not in ("catalog.json", "catalog.json.sig") and
                not re.fullmatch(r"icons/[a-z0-9][a-z0-9-]{2,39}\.png", name)):
            raise ValueError(f"Unexpected candidate catalog entry: {name}")
        (destination / name).write_bytes(subprocess.check_output(["git", "cat-file", "blob", oid], cwd=cwd))
    return destination


def retained_hub_assets(release: dict | None) -> tuple[str, ...]:
    if release and not release["isDraft"] and any(asset["name"] == PUBLIC_KEY for asset in release["assets"]):
        return (PUBLIC_KEY,)
    return ()


def verify_bootstrap(directory: Path, version: str, key: Path) -> None:
    fingerprint = public_key_der_sha256(key)
    legacy_key = directory / PUBLIC_KEY
    if legacy_key.exists() and public_key_der_sha256(legacy_key) != fingerprint:
        raise ValueError("Hub public key differs from the repository release trust anchor")
    archive = directory / BOOTSTRAP
    verify_detached(archive, directory / (BOOTSTRAP + ".sig"), key)
    with tarfile.open(archive, "r:gz") as package:
        for name, expected in (("hub/VERSION", version), ("hub/official-release-key.sha256", fingerprint)):
            member = package.getmember(name)
            if not member.isfile() or member.size > 256 or package.extractfile(member).read().decode().strip() != expected:
                raise ValueError(f"Unexpected {name} in signed bootstrap")


def newest_public_hub(repo: str) -> tuple[int, int, int] | None:
    """Return the newest published stable Hub, independently of other components and drafts."""
    versions = []
    page = 1
    while True:
        endpoint = f"repos/{repo}/releases?per_page=100&page={page}"
        if os.environ.get("GH_TOKEN"):
            releases = json.loads(command("gh", "api", "--hostname", "github.com", endpoint))
        else:
            with urllib.request.urlopen(f"https://api.github.com/{endpoint}", timeout=30) as response:
                releases = json.load(response)
        for release in releases:
            tag = release["tag_name"]
            if not release["draft"] and not release["prerelease"] and re.fullmatch(r"v(?:0|[1-9]\d*)(?:\.(?:0|[1-9]\d*)){2}", tag):
                versions.append(parse_version(tag[1:]))
        if len(releases) < 100:
            return max(versions, default=None)
        page += 1


def prepare_stable_files(
    directory: Path,
    version: str,
    signing_key: Path,
    *,
    auto_update: bool = True,
    suppress_update: bool = False,
) -> None:
    payload, signature = (directory / name for name in STABLE_FILES)
    expected = build_stable_release(
        version,
        directory / BOOTSTRAP,
        auto_update=auto_update,
        suppress_update=suppress_update,
    )
    if not payload.exists():
        payload.write_bytes(expected)
    elif parse_stable_release(payload.read_bytes()) != parse_stable_release(expected):
        raise ValueError("Retained stable manifest differs from the signed bootstrap")
    if not signature.exists():
        sign_detached(payload, signing_key, signature)


def verify_stable_files(version: str, archive: Path, payload: Path, signature: Path, key: Path) -> dict:
    verify_detached(payload, signature, key)
    record = parse_stable_release(payload.read_bytes())
    expected = parse_stable_release(
        build_stable_release(
            version,
            archive,
            auto_update=record.get("autoUpdate", True),
            suppress_update=record.get("suppressUpdate", False),
        )
    )
    if record != expected:
        raise ValueError("Signed stable manifest differs from the public bootstrap")
    return record


def read_stable(head: str, key: Path, directory: Path, replacement: dict | None = None) -> tuple[dict, bool]:
    entries = command("git", "ls-tree", head).splitlines()
    for entry in entries:
        meta, name = entry.split("\t", 1)
        mode, kind, oid = meta.split()
        if mode != "100644" or kind != "blob" or name not in STABLE_FILES:
            raise ValueError("Unexpected file on hub-stable")
        (directory / name).write_bytes(subprocess.check_output(["git", "cat-file", "blob", oid]))
    payload, sig = (directory / name for name in STABLE_FILES)
    record = parse_stable_release(payload.read_bytes())
    try:
        verify_detached(payload, sig, key)
    except (SignatureError, FileNotFoundError):
        if replacement is None or record != replacement:
            raise
        return record, False
    return record, True


def check_hub_publication(repo: str, version: str, key: Path) -> None:
    # A previous run may have made its tag public but failed before advancing hub-stable.
    published = newest_public_hub(repo)
    if published is not None and parse_version(version) <= published:
        raise ValueError(f"Hub v{version} must be newer than already published Hub tags")
    head = branch_head(STABLE_REF)
    if head:
        with tempfile.TemporaryDirectory() as tmp:
            current, _ = read_stable(head, key, Path(tmp))
        if parse_version(version) <= parse_version(current["version"]):
            raise ValueError(f"Hub v{version} must be newer than hub-stable")


def promote_stable(directory: Path, key: Path, repo: str) -> None:
    """Publish the already verified public pair as a single fast-forward-only ref update."""
    payload, sig = (directory / name for name in STABLE_FILES)
    verify_detached(payload, sig, key)
    proposed = parse_stable_release(payload.read_bytes())
    version = parse_version(proposed["version"])
    objects = [(name, command("git", "hash-object", "-w", "--no-filters", str(directory / name))) for name in STABLE_FILES]
    entries = "".join(f"100644 blob {oid}\t{name}\n" for name, oid in objects)
    tree = subprocess.check_output(["git", "mktree"], input=entries.encode()).decode().strip()
    for _ in range(3):
        head = branch_head(STABLE_REF)
        if head:
            with tempfile.TemporaryDirectory() as tmp:
                previous, valid_signature = read_stable(head, key, Path(tmp), replacement=proposed)
            prior_version = parse_version(previous["version"])
            if prior_version > version:
                return  # An older public release was retried after a later promotion.
            if prior_version == version and {k: previous[k] for k in STABLE_CORE_FIELDS} != {
                k: proposed[k] for k in STABLE_CORE_FIELDS
            }:
                raise ValueError("Refusing to change the bootstrap advertised for an existing Hub version")
            if valid_signature and previous == proposed:
                return  # Avoid redundant commits when re-signing an already-promoted Hub release.
            if command("git", "rev-parse", f"{head}^{{tree}}") == tree:
                return
        else:
            newest = newest_public_hub(repo)
            if newest is not None and newest > version:
                return  # A later public tag already superseded this retry.
        parent = ["-p", head] if head else []
        tip = command("git", "-c", "user.name=Plugin Hub Releases", "-c", "user.email=release@users.noreply.github.com",
                      "-c", "commit.gpgSign=false", "commit-tree", tree, *parent, "-m", f"Publish {proposed['releaseTag']}")
        result = subprocess.run(["git", "push", "origin", f"{tip}:{STABLE_REF}"])
        if not result.returncode:
            return
        if branch_head(STABLE_REF) == head:
            result.check_returncode()
    raise RuntimeError("hub-stable changed during publication; retry the same release")


def _write_catalog_tree(repo_dir: Path, directory: Path) -> str:
    with tempfile.TemporaryDirectory(prefix="xmhub-cat-idx-") as tmp:
        env = os.environ.copy()
        env["GIT_INDEX_FILE"] = str(Path(tmp) / "index")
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
        return subprocess.check_output(["git", "-C", str(repo_dir), "write-tree"], env=env).decode("ascii").strip()


def promote_catalog(
    candidate_dir: Path,
    base_head: str | None,
    public_key: Path,
    message: str,
    *,
    repo_dir: Path = ROOT,
    catalog_ref: str = CATALOG_REF,
    manifest_format: str = MANIFEST_FORMAT_COMPAT,
) -> str | None:
    """Verify and advance the selected catalog ref as a single fast-forward-only commit."""
    _read_index(candidate_dir, public_key, manifest_format=manifest_format)
    tree = _write_catalog_tree(repo_dir, candidate_dir)
    if base_head and command("git", "-C", str(repo_dir), "rev-parse", f"{base_head}^{{tree}}") == tree:
        return None
    parent = ["-p", base_head] if base_head else []
    tip = command(
        "git", "-C", str(repo_dir),
        "-c", "user.name=Plugin Hub Releases",
        "-c", "user.email=release@users.noreply.github.com",
        "-c", "commit.gpgSign=false",
        "commit-tree", tree, *parent, "-m", message,
    )
    lease = f"--force-with-lease={catalog_ref}:{base_head or ''}"
    push = subprocess.run(["git", "-C", str(repo_dir), "push", lease, "origin", f"{tip}:{catalog_ref}"])
    if push.returncode:
        actual = branch_head(catalog_ref, cwd=repo_dir)
        if actual == base_head:
            push.check_returncode()
        if actual != tip:
            raise RuntimeError("CATALOG_BASE_CHANGED: catalog advanced; re-run Release workflow")
    return tip


def confirm_public_assets(repo: str, tag: str, assets: Path) -> None:
    """The raw index must only advertise bytes available to an unauthenticated NAS."""
    for path in sorted(assets.iterdir()):
        expected = sha256_digest(path)
        url = f"https://github.com/{repo}/releases/download/{tag}/{path.name}"
        for attempt in range(5):
            try:
                with urllib.request.urlopen(url, timeout=30) as response:
                    h = hashlib.sha256()
                    remaining = path.stat().st_size
                    while block := response.read(min(1024 * 1024, remaining + 1)):
                        remaining -= len(block)
                        if remaining < 0:
                            raise ValueError(f"Public asset exceeds expected size: {path.name}")
                        h.update(block)
                    digest = h.hexdigest()
                break
            except (urllib.error.URLError, TimeoutError):
                if attempt == 4:
                    raise
                time.sleep(2 ** attempt)
        if expected != digest:
            raise ValueError(f"Public asset bytes have changed: {path.name}")

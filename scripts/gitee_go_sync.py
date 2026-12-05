#!/usr/bin/env python3
"""Entrypoint executed inside Gitee Go to pull GitHub Release assets and update Gitee branches."""

import argparse
from pathlib import Path
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts import mirror_gitee_release as mirror_release
from scripts import mirror_gitee_repository as mirror_repo


def run_sync(payload_dir, *, check=False):
    started = time.monotonic()
    payload_root = Path(payload_dir)
    manifest_path = payload_root / "sync-request.json"
    manifest = mirror_release.load_sync_manifest(manifest_path)

    token = None if check else mirror_release.resolve_gitee_token()
    if not check and not token:
        raise mirror_release.MirrorError(
            "Missing Gitee API token: set XMHUB_MIRROR_TOKEN in Gitee Go variables "
            "(the GITEE_ prefix is reserved by Gitee Go) or GITEE_TOKEN locally."
        )

    mirrors = mirror_release.configured_github_mirrors()
    request_id = manifest.get("requestId", "unknown")
    releases = manifest.get("releases", [])
    print(
        f"Starting Gitee mirror sync {request_id}: {len(releases)} release(s), "
        f"mirror fallbacks={len(mirrors)}",
        flush=True,
    )

    with tempfile.TemporaryDirectory() as directory:
        repo = Path(directory)
        mirror_repo.git(repo, "init", "--bare", "--quiet")
        if not mirror_repo.head(repo, mirror_repo.GITEE + ".git", "main"):
            mirror_repo.sync_from_payload(repo, "main", payload_root, token=token, check=check)

        verified_inventory = mirror_release.sync_from_manifest(
            manifest_path, token=token, verify_only=check
        )
        source_releases = {
            item["tag_name"]: item for item in releases if isinstance(item, dict) and item.get("tag_name")
        }
        for branch in ("catalog", "hub-stable", "main"):
            mirror_repo.sync_from_payload(
                repo,
                branch,
                payload_root,
                verified_inventory=verified_inventory,
                source_releases=source_releases,
                token=token,
                check=check,
            )

    elapsed = time.monotonic() - started
    print(f"Completed Gitee mirror sync {request_id} in {elapsed:.1f}s", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--payload-dir",
        default=str(ROOT / "sync-payload"),
        help="Path to staged sync-payload directory (defaults to repo sync-payload)",
    )
    parser.add_argument("--check", action="store_true", help="Verify mirror state without writing to Gitee")
    args = parser.parse_args()
    run_sync(args.payload_dir, check=args.check)


if __name__ == "__main__":
    try:
        main()
    except (mirror_release.MirrorError, OSError, ValueError) as exc:
        sys.exit(str(exc))

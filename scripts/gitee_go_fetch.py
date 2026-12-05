#!/usr/bin/env python3
"""Download and SHA-256 verify pending GitHub Release assets inside Gitee Go (zero tokens)."""

import argparse
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts import mirror_gitee_release as mirror_release


def fetch_pending_assets(manifest_path, output_dir):
    started = time.monotonic()
    manifest = mirror_release.load_sync_manifest(manifest_path)
    raw_mirrors = manifest.get("githubMirrors")
    extra_mirrors = raw_mirrors if raw_mirrors else None
    mirrors = mirror_release.configured_github_mirrors(extra_mirrors)

    releases = manifest.get("releases", [])
    request_id = manifest.get("requestId", "unknown")
    out_root = Path(output_dir)
    out_root.mkdir(parents=True, exist_ok=True)
    print(
        f"Starting Gitee Go asset fetch {request_id}: {len(releases)} pending release(s), "
        f"mirror fallbacks={len(mirrors)}",
        flush=True,
    )

    if not releases:
        (out_root / ".keep").write_text(f"{request_id}\n", encoding="utf-8")
        print(f"No pending release attachments for {request_id}; staged placeholder.", flush=True)
        return []

    fetched = []
    for release in releases:
        tag = release["tag_name"]
        mirror_release.path_component(tag)
        assets = mirror_release.github_assets(release)
        tag_dir = out_root / tag
        tag_dir.mkdir(parents=True, exist_ok=True)
        for name, asset in assets.items():
            path = f"/releases/download/{tag}/{name}"
            source_url = f"https://github.com/{mirror_release.PROJECT}{path}"
            if asset["browser_download_url"] != source_url:
                raise mirror_release.MirrorError(f"{tag}/{name}: unexpected GitHub asset URL.")
            dest = tag_dir / name
            mirror_release.download_source_asset(source_url, asset, dest, extra_mirrors=extra_mirrors)
            fetched.append(dest)
            print(f"Fetched & verified SHA-256: {tag}/{name} ({asset['size']} bytes)", flush=True)

    elapsed = time.monotonic() - started
    print(f"Completed fetching {len(fetched)} asset(s) for {request_id} in {elapsed:.1f}s", flush=True)
    return fetched


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--manifest",
        default=str(ROOT / "sync-payload" / "sync-request.json"),
        help="Path to staged sync-request.json manifest",
    )
    parser.add_argument(
        "--output-dir",
        default=str(ROOT / "release-assets"),
        help="Directory where downloaded release assets are staged for release@gitee",
    )
    args = parser.parse_args()
    fetch_pending_assets(args.manifest, args.output_dir)


if __name__ == "__main__":
    try:
        main()
    except (mirror_release.MirrorError, OSError, ValueError) as exc:
        sys.exit(str(exc))

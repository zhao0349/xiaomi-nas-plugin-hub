#!/usr/bin/env python3
"""Pull verified GitHub releases/branches inside CNB and push assets over Tencent Cloud intranet.

This script is intentionally self-contained (Python 3.10+ stdlib, git, openssl only)
so it runs directly inside the minimal CNB mirror repository without importing hub/.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess as subprocess
import sys
import tempfile

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from cnb_mirror_api import (  # noqa: E402
    API_OPENER as API_OPENER,
    CHUNK as CHUNK,
    CNB_API_DEFAULT as CNB_API_DEFAULT,
    CNB_WEB as CNB_WEB,
    CONTENT_RANGE_RE as CONTENT_RANGE_RE,
    DEFAULT_GITHUB_MIRRORS as DEFAULT_GITHUB_MIRRORS,
    GITHUB as GITHUB,
    GITHUB_ALLOWED_HOSTS as GITHUB_ALLOWED_HOSTS,
    GITHUB_API as GITHUB_API,
    HEADERS as HEADERS,
    HUB_TAG_RE as HUB_TAG_RE,
    MAX_ARCHIVE_BYTES as MAX_ARCHIVE_BYTES,
    MAX_GITHUB_MIRRORS as MAX_GITHUB_MIRRORS,
    MAX_PACKAGE_BYTES as MAX_PACKAGE_BYTES,
    OFFICIAL_PUBLIC_KEY_REL as OFFICIAL_PUBLIC_KEY_REL,
    OFFICIAL_PUBLIC_KEY_SHA256 as OFFICIAL_PUBLIC_KEY_SHA256,
    PLUGIN_ID_RE as PLUGIN_ID_RE,
    PROJECT as PROJECT,
    PUBLIC_OPENER as PUBLIC_OPENER,
    RANGE_CHUNK as RANGE_CHUNK,
    RANGE_THRESHOLD as RANGE_THRESHOLD,
    RANGE_WORKERS as RANGE_WORKERS,
    RECEIPT_RE as RECEIPT_RE,
    SHA256_RE as SHA256_RE,
    STABLE_FIELDS as STABLE_FIELDS,
    STABLE_OPTIONAL as STABLE_OPTIONAL,
    TRANSIENT_GIT_ERRORS as TRANSIENT_GIT_ERRORS,
    TRANSIENT_HTTP_CODES as TRANSIENT_HTTP_CODES,
    MirrorError as MirrorError,
    NoRedirect as NoRedirect,
    PublicRedirect as PublicRedirect,
    _RangeNotSupported as _RangeNotSupported,
    _download_range_parallel as _download_range_parallel,
    _download_single_stream as _download_single_stream,
    _fetch_range_chunk as _fetch_range_chunk,
    _is_private_or_invalid_host as _is_private_or_invalid_host,
    _parse_content_range as _parse_content_range,
    _sha256_file as _sha256_file,
    _with_ttl_zero as _with_ttl_zero,
    cnb_api_base as cnb_api_base,
    cnb_assets_by_name as cnb_assets_by_name,
    cnb_create_release as cnb_create_release,
    cnb_git_remote as cnb_git_remote,
    cnb_list_releases as cnb_list_releases,
    cnb_patch_release as cnb_patch_release,
    cnb_release_by_tag as cnb_release_by_tag,
    cnb_repo_slug as cnb_repo_slug,
    decode_sync_manifest_gz as decode_sync_manifest_gz,
    download_source_asset as download_source_asset,
    github_assets as github_assets,
    github_release as github_release,
    github_releases_all as github_releases_all,
    path_component as path_component,
    read_json as read_json,
    resolve_cnb_token as resolve_cnb_token,
    upload_cnb_asset as upload_cnb_asset,
    verify_detached_sig as verify_detached_sig,
    _legacy_credential_helper as _legacy_credential_helper,
    configured_github_mirrors as configured_github_mirrors,
    fetch_branch as fetch_branch,
    fetch_github_branch as fetch_github_branch,
    git as git,
    git_supports_config_env as git_supports_config_env,
    github_head as github_head,
    head as head,
    merge_mirror_lists as merge_mirror_lists,
    verify_pinned_public_key as verify_pinned_public_key,
)
from cnb_mirror_releases import (  # noqa: E402
    CNB_MAIN_KEPT_EXACT as CNB_MAIN_KEPT_EXACT,
    _asset_already_verified as _asset_already_verified,
    _compose_release_body as _compose_release_body,
    _latest_stable_hub_tag as _latest_stable_hub_tag,
    _strip_receipt as _strip_receipt,
    compute_receipt as compute_receipt,
    entries as entries,
    license_file as license_file,
    main_tree as main_tree,
    mirror_readme as mirror_readme,
    read_stable_manifest as read_stable_manifest,
    sync_releases as sync_releases,
    verify_and_inspect_catalog as verify_and_inspect_catalog,
    verify_package_digest as verify_package_digest,
)

ROOT = Path(__file__).resolve().parents[1]


def _commit_and_push_branch(
    repo: Path,
    cnb_remote: str,
    branch: str,
    tree: str,
    parent: str | None,
    parent_tree: str | None,
    source_label: str,
    *,
    check: bool,
    token: str | None,
) -> None:
    target_ref = f"refs/heads/{branch}"
    if parent_tree == tree:
        print(f"CNB {branch} already matches GitHub {source_label}", flush=True)
        return
    if check:
        print(f"Verified CNB {branch} tree {tree} from {source_label}", flush=True)
        return
    parents = ["-p", parent] if parent else []
    commit = git(
        repo,
        "-c", "user.name=Plugin Hub Releases",
        "-c", "user.email=release@users.noreply.github.com",
        "-c", "commit.gpgSign=false",
        "commit-tree", tree, *parents,
        "-m", f"Mirror {branch} from {source_label}",
    ).decode("ascii").strip()
    git(repo, "push", cnb_remote, f"{commit}:{target_ref}", push=True, cnb_token=token, cnb_remote=cnb_remote)
    print(f"Updated CNB {branch} to {commit} from {source_label}", flush=True)


def _collect_target_releases(
    target_tag: str,
    required_tags: set[str],
    manifest_doc: dict | None,
) -> list[dict]:
    by_tag: dict[str, dict] = {}
    if manifest_doc is not None:
        for rel in manifest_doc.get("releases") or []:
            tag = rel.get("tag_name")
            if tag:
                by_tag[tag] = rel
    else:
        for rel in github_releases_all():
            tag = rel.get("tag_name")
            if tag:
                by_tag[tag] = rel

    wanted = set(required_tags) | {"v1.1.0"}
    if target_tag:
        wanted.add(target_tag)
    for missing in sorted(wanted - set(by_tag)):
        by_tag[missing] = github_release(missing)
    selected = list(by_tag.values()) if not target_tag else [by_tag[t] for t in wanted]
    selected.sort(key=lambda r: (r.get("published_at") or "", r.get("tag_name") or ""))
    return selected


def run_sync(
    *,
    tag: str = "",
    force: bool = False,
    check: bool = False,
    manifest_file: Path | None = None,
    public_key: Path = ROOT / OFFICIAL_PUBLIC_KEY_REL,
    expected_pub_sha256: str = OFFICIAL_PUBLIC_KEY_SHA256,
    api_base: str | None = None,
    slug: str | None = None,
    cnb_remote: str | None = None,
    token: str | None = None,
) -> dict:
    verify_pinned_public_key(public_key, expected_pub_sha256)
    resolved_token = None if check else resolve_cnb_token(token)
    if not check and not resolved_token:
        raise MirrorError("CNB_TOKEN is required to sync releases and branches to CNB")
    resolved_api = cnb_api_base(api_base)
    resolved_slug = cnb_repo_slug(slug)
    resolved_remote = cnb_git_remote(cnb_remote)

    env_mirrors = configured_github_mirrors()
    manifest_doc: dict | None = None
    if manifest_file is not None and manifest_file.is_file():
        manifest_doc = json.loads(manifest_file.read_text(encoding="utf-8"))
    elif os.getenv("SYNC_MANIFEST_GZ"):
        manifest_doc = decode_sync_manifest_gz(os.environ["SYNC_MANIFEST_GZ"])
    if manifest_doc and manifest_doc.get("githubMirrors"):
        env_mirrors = merge_mirror_lists(env_mirrors, configured_github_mirrors(manifest_doc["githubMirrors"]))

    initial_mirrors = merge_mirror_lists(env_mirrors, DEFAULT_GITHUB_MIRRORS)

    with tempfile.TemporaryDirectory(prefix="xmhub-cnb-sync-") as tmp:
        tmp_path = Path(tmp)
        work = tmp_path / "repo.git"
        work.mkdir()
        git(work, "init", "--bare", "--quiet")

        main_sha = fetch_github_branch(work, "main", mirrors=initial_mirrors)
        catalog_sha = fetch_github_branch(work, "catalog", mirrors=initial_mirrors)
        has_stable = bool(github_head(work, "hub-stable", mirrors=initial_mirrors))
        stable_sha = fetch_github_branch(work, "hub-stable", mirrors=initial_mirrors) if has_stable else None

        cat_tree, required_tags, catalog_mirrors = verify_and_inspect_catalog(
            work, catalog_sha, tmp_path / "verify-catalog", public_key
        )
        effective_mirrors = merge_mirror_lists(env_mirrors, catalog_mirrors or (), DEFAULT_GITHUB_MIRRORS)

        stable_tree: str | None = None
        stable_manifest: dict | None = None
        if stable_sha:
            stable_dir = tmp_path / "verify-stable"
            stable_dir.mkdir()
            stable_tree, stable_manifest = read_stable_manifest(work, stable_sha, stable_dir, public_key)
            required_tags.add(stable_manifest["releaseTag"])

        target_releases = _collect_target_releases(tag, required_tags, manifest_doc)

        if not check:
            assert resolved_token is not None
            # Ensure main exists on CNB before creating releases targeting main.
            cnb_main_parent = (
                fetch_branch(work, resolved_remote, "main", cnb_token=resolved_token)
                if head(work, resolved_remote, "main", cnb_token=resolved_token)
                else None
            )
            cnb_main_ptree = git(work, "rev-parse", f"{cnb_main_parent}^{{tree}}").decode("ascii").strip() if cnb_main_parent else None
            if cnb_main_parent is None:
                init_tree = main_tree(work, main_sha, public_key, expected_pub_sha256=expected_pub_sha256, stable_tag=None)
                _commit_and_push_branch(work, resolved_remote, "main", init_tree, None, None, main_sha, check=False, token=resolved_token)

            verified_inventory = sync_releases(
                target_releases,
                api_base=resolved_api,
                slug=resolved_slug,
                token=resolved_token,
                mirrors=effective_mirrors,
                force=force,
                catalog_pins={(pkg["releaseTag"], pkg["assetName"]): pkg["sha256"]
                              for pkg in json.loads((tmp_path / "verify-catalog/catalog.json").read_bytes())["packages"]
                              if pkg.get("releaseTag") and pkg.get("assetName")},
            )

            # Re-verify catalog & stable against the CNB verified inventory before advancing branches.
            verify_and_inspect_catalog(
                work, catalog_sha, tmp_path / "reverify-catalog", public_key, verified_inventory=verified_inventory
            )
            if stable_manifest is not None:
                stag = stable_manifest["releaseTag"]
                if verified_inventory.get(stag, {}).get(stable_manifest["assetName"]) != (stable_manifest["assetSize"], stable_manifest["sha256"]):
                    raise MirrorError(f"CNB does not have verified Hub archive {stag}/{stable_manifest['assetName']}")
                sig_name = f"{stable_manifest['assetName']}.sig"
                if sig_name not in verified_inventory.get(stag, {}):
                    raise MirrorError(f"CNB does not have verified Hub signature {stag}/{sig_name}")

            cnb_cat_parent = (
                fetch_branch(work, resolved_remote, "catalog", cnb_token=resolved_token)
                if head(work, resolved_remote, "catalog", cnb_token=resolved_token)
                else None
            )
            cnb_cat_ptree = git(work, "rev-parse", f"{cnb_cat_parent}^{{tree}}").decode("ascii").strip() if cnb_cat_parent else None
            _commit_and_push_branch(
                work, resolved_remote, "catalog", cat_tree, cnb_cat_parent, cnb_cat_ptree, catalog_sha, check=False, token=resolved_token
            )

            if stable_tree is not None and stable_sha is not None:
                cnb_st_parent = (
                    fetch_branch(work, resolved_remote, "hub-stable", cnb_token=resolved_token)
                    if head(work, resolved_remote, "hub-stable", cnb_token=resolved_token)
                    else None
                )
                cnb_st_ptree = git(work, "rev-parse", f"{cnb_st_parent}^{{tree}}").decode("ascii").strip() if cnb_st_parent else None
                _commit_and_push_branch(
                    work, resolved_remote, "hub-stable", stable_tree, cnb_st_parent, cnb_st_ptree, stable_sha, check=False, token=resolved_token
                )

            cnb_main_parent = (
                fetch_branch(work, resolved_remote, "main", cnb_token=resolved_token)
                if head(work, resolved_remote, "main", cnb_token=resolved_token)
                else None
            )
            cnb_main_ptree = git(work, "rev-parse", f"{cnb_main_parent}^{{tree}}").decode("ascii").strip() if cnb_main_parent else None
            promoted_tag = stable_manifest["releaseTag"] if stable_manifest else None
            new_main_tree = main_tree(
                work, main_sha, public_key, expected_pub_sha256=expected_pub_sha256, stable_tag=promoted_tag
            )
            _commit_and_push_branch(
                work, resolved_remote, "main", new_main_tree, cnb_main_parent, cnb_main_ptree, main_sha, check=False, token=resolved_token
            )
        else:
            promoted_tag = stable_manifest["releaseTag"] if stable_manifest else None
            main_tree(work, main_sha, public_key, expected_pub_sha256=expected_pub_sha256, stable_tag=promoted_tag)

        return {
            "releaseCount": len(target_releases),
            "stableTag": stable_manifest["releaseTag"] if stable_manifest else None,
            "mirrors": effective_mirrors,
        }


def bootstrap_main(
    *,
    source_root: Path = ROOT,
    check: bool = False,
    cnb_remote: str | None = None,
    token: str | None = None,
    expected_pub_sha256: str = OFFICIAL_PUBLIC_KEY_SHA256,
) -> str:
    public_key = source_root / OFFICIAL_PUBLIC_KEY_REL
    verify_pinned_public_key(public_key, expected_pub_sha256)
    resolved_token = None if check else resolve_cnb_token(token)
    if not check and not resolved_token:
        raise MirrorError("CNB_TOKEN is required to bootstrap CNB main")
    resolved_remote = cnb_git_remote(cnb_remote)

    with tempfile.TemporaryDirectory(prefix="xmhub-cnb-bootstrap-") as tmp:
        work = Path(tmp) / "repo.git"
        work.mkdir()
        git(work, "init", "--bare", "--quiet")

        kept_exact = CNB_MAIN_KEPT_EXACT
        git(work, "read-tree", "--empty")
        selected = bytearray()
        for item in sorted(p for p in source_root.rglob("*") if p.is_file()):
            rel = item.relative_to(source_root).as_posix()
            if rel != "README.md" and rel not in kept_exact and not license_file(rel):
                continue
            payload = mirror_readme(item.read_bytes(), None) if rel == "README.md" else item.read_bytes()
            blob = git(work, "hash-object", "-w", "--stdin", data=payload).strip()
            mode = b"100755 blob " if rel == "install.sh" else b"100644 blob "
            selected.extend(mode + blob + b"\t" + rel.encode("utf-8") + b"\0")
        git(work, "update-index", "-z", "--index-info", data=bytes(selected))
        tree = git(work, "write-tree").decode("ascii").strip()

        parent = (
            fetch_branch(work, resolved_remote, "main", cnb_token=resolved_token)
            if not check and head(work, resolved_remote, "main", cnb_token=resolved_token)
            else None
        )
        parent_tree = git(work, "rev-parse", f"{parent}^{{tree}}").decode("ascii").strip() if parent else None
        _commit_and_push_branch(
            work,
            resolved_remote,
            "main",
            tree,
            parent,
            parent_tree,
            "local-checkout",
            check=check,
            token=resolved_token,
        )
        return tree


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sync_cmd = sub.add_parser("sync", help="sync GitHub releases, catalog, hub-stable, and main to CNB")
    sync_cmd.add_argument("--tag", default=os.getenv("TARGET_TAG", ""), help="Specific GitHub release tag to prioritize")
    sync_cmd.add_argument("--force", action="store_true", help="Re-upload even when receipts already match")
    sync_cmd.add_argument("--check", action="store_true", help="Verify GitHub state without pushing to CNB")
    sync_cmd.add_argument("--manifest-file", type=Path, default=None, help="Optional JSON manifest file")

    boot_cmd = sub.add_parser("bootstrap-main", help="one-time push of minimal main branch to initialize CNB")
    boot_cmd.add_argument("--check", action="store_true", help="Build and verify minimal main tree without pushing")

    args = parser.parse_args(argv)
    if args.command == "bootstrap-main":
        bootstrap_main(check=args.check)
    else:
        force = args.force or os.getenv("FORCE_SYNC", "").strip().lower() in {"1", "true", "yes"}
        run_sync(tag=args.tag.strip(), force=force, check=args.check, manifest_file=args.manifest_file)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (MirrorError, OSError, ValueError) as exc:
        sys.exit(str(exc))

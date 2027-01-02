"""Assembly and publication orchestration helpers for scripts/actions_release.py."""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path
from typing import Any

from hub.manifest import MANIFEST_FORMAT_COMPAT, MANIFEST_FORMAT_DECLARATIVE
from hub.signing import ensure_signing_key, public_key_der_sha256, sha256_digest
from scripts import build_plugin_sdk as sdk
from scripts import publish_signed_release as publication
from scripts.build_bootstrap import build_bootstrap, external_signing_key
from scripts.build_catalog import ALL_PLUGIN_IDS
from scripts.prepare_catalog_branch import _read_index, verify_batch_assets, verify_batch_candidate
from scripts.verify_pcbackup_companion import verify_companion_release

PLUGINS_KEEP_VERSIONS = 2


def assemble(args, commit: str, work: Path, *, deps: Any) -> None:
    args.output.mkdir(parents=True, exist_ok=True)
    attest_checksums = getattr(args, "attest_checksums", None)
    if attest_checksums is not None and attest_checksums.resolve().is_relative_to(args.output.resolve()):
        raise ValueError("Keep attestation checksums outside the staged deps.output directory")
    key = external_signing_key(args.signing_key, deps.ROOT, args.output)
    public_key = args.output / "signer.pub"
    pin = ensure_signing_key(key, public_key)
    if not args.rehearsal and pin != public_key_der_sha256(deps.OFFICIAL):
        raise ValueError("The signing key does not match the release identity")
    mode = "ci-ephemeral-test-key" if args.rehearsal else "release-key"

    if args.target == deps.PLUGINS_TARGET or args.target in ALL_PLUGIN_IDS:
        deps._assemble_plugins(args, commit, key, public_key, work)
        return

    tag, names, _, _ = deps.release_info(args.target, commit)
    assets = args.output / "assets"
    assets.mkdir(parents=True)
    current = None
    if not args.rehearsal and args.target == "hub":
        head = publication.branch_head(publication.CATALOG_REF, cwd=deps.ROOT)
        if head:
            current = publication.export_index(head, work / "raw", cwd=deps.ROOT)
    previous = None if args.rehearsal else deps.existing_release(tag)
    deps.check_draft_source(tag, previous, commit)
    if args.target == "hub":
        names.extend(publication.retained_hub_assets(previous))
    uploaded = {a["name"] for a in (previous or {}).get("assets", []) if a["state"].lower() == "uploaded"}
    if previous and not previous["isDraft"] and uploaded != set(names):
        raise ValueError(f"Published release {tag} is immutable; publish a new version")
    if previous and previous["isDraft"] and (
        uploaded - set(names)
        or any(a["state"].lower() != "uploaded" for a in previous.get("assets", []))
    ):
        raise ValueError(f"Draft {tag} has unexpected or unfinished assets; inspect or delete the draft before retrying")

    built_subjects: list[Path] = []
    # Even a complete SDK draft must still match a deterministic build of this commit.
    if previous and uploaded == set(names) and not (args.target == deps.SDK_TARGET and previous["isDraft"]):
        deps.output("gh", "release", "download", tag, "--repo", deps.REPOSITORY, "--dir", assets)
        if args.target == "hub":
            deps._prepare_hub_stable_files(assets, work, args.output / "stable", tag[1:], key, public_key)
    elif args.target == "hub":
        build_bootstrap(commit, key, current, assets)
        (assets / publication.PUBLIC_KEY).unlink()
        for name in sorted(uploaded.intersection(names)):
            deps.output("gh", "release", "download", tag, "--repo", deps.REPOSITORY,
                   "--pattern", name, "--dir", assets, "--clobber")
        deps._prepare_hub_stable_files(assets, work, args.output / "stable", tag[1:], key, public_key)
        if publication.BOOTSTRAP not in uploaded:
            built_subjects.append(assets / publication.BOOTSTRAP)
    elif args.target == deps.SDK_TARGET:
        archive_name, _ = names
        sdk_version = tag.removeprefix("sdk-v")
        draft_dir = work / "draft-sdk"
        if uploaded:
            draft_dir.mkdir()
            deps.output("gh", "release", "download", tag, "--repo", deps.REPOSITORY,
                   "--dir", draft_dir)
            if {p.name for p in draft_dir.iterdir()} != uploaded:
                raise ValueError(f"Draft {tag} changed during assembly")
        build_dir = work / "sdk-build"
        sdk.build_release(build_dir, deps.ROOT, sdk_version, commit, key, draft=draft_dir if uploaded else None)
        for name in names:
            shutil.move(build_dir / name, assets / name)
        if uploaded != set(names):
            built_subjects.append(assets / archive_name)
    elif args.target == deps.COMPANION_TARGET:
        zip_name, sig_name = names
        if zip_name in uploaded:
            raise ValueError(
                f"Draft release {tag} has unsigned {zip_name}; delete the draft release and retry"
            )
        if not args.companion_zip or args.companion_zip.name != zip_name:
            raise ValueError(f"Expected the Windows-tested {zip_name}")
        if sig_name in uploaded:
            shutil.copyfile(args.companion_zip, assets / zip_name)
            deps.output("gh", "release", "download", tag, "--repo", deps.REPOSITORY,
                   "--pattern", sig_name, "--dir", assets, "--clobber")
            verify_companion_release(release_dir=assets, public_key=public_key)
            manifest_work = work / "companion-manifest"
            manifest_work.mkdir()
            shutil.copyfile(assets / zip_name, manifest_work / zip_name)
            deps.sign_companion_zip(manifest_work / zip_name, signing_key=key, signing_mode=mode, download_url=deps._companion_url(tag))
            shutil.move(manifest_work / "companion-release.json", args.output / "companion-release.json")
            deps._verify_companion_manifest(args.output / "companion-release.json", tag, mode)
        else:
            shutil.copyfile(args.companion_zip, work / zip_name)
            deps.sign_companion_zip(work / zip_name, signing_key=key, signing_mode=mode, download_url=deps._companion_url(tag))
            for name in names:
                shutil.move(work / name, assets / name)
            shutil.move(work / "companion-release.json", args.output / "companion-release.json")
            deps._verify_companion_manifest(args.output / "companion-release.json", tag, mode)
        built_subjects.append(assets / zip_name)

    if {p.name for p in assets.iterdir()} != set(names):
        raise ValueError(f"Unexpected assets for {tag}")
    if args.target == deps.COMPANION_TARGET:
        verify_companion_release(release_dir=assets, public_key=public_key)
    elif args.target == deps.SDK_TARGET:
        minimum = (deps.ROOT / sdk.MIN_HUB_PATH).read_text(encoding="ascii").strip()
        sdk.verify_release(assets, tag.removeprefix("sdk-v"), minimum, public_key)
    elif args.target == "hub":
        publication.verify_bootstrap(assets, tag[1:], public_key)
        stable_out = args.output / "stable"
        publication.verify_stable_files(
            tag[1:], assets / publication.BOOTSTRAP,
            stable_out / publication.MANIFEST_NAME, stable_out / publication.SIGNATURE_NAME, public_key,
        )
    deps._write_attest_checksums(attest_checksums, args.output, built_subjects, rehearsal=args.rehearsal)
    print(f"Verified {tag} ({mode})")


def _publish_plugins(
    deps: Any,
    commit: str,
    staged: Path,
    work: Path,
    *,
    manifest_format: str | None = None,
) -> None:
    plan = json.loads((staged / "plan.json").read_text(encoding="utf-8"))
    resolved_format = plan.get("manifestFormat") or MANIFEST_FORMAT_COMPAT
    if manifest_format is not None and manifest_format != resolved_format:
        raise ValueError(
            f"Staged plan manifestFormat {resolved_format!r} differs from requested {manifest_format!r}"
        )
    plugins_tag, catalog_ref, plugins_title = deps._plugin_channel_targets(resolved_format)
    if plan.get("tag") and plan["tag"] != plugins_tag:
        raise ValueError(f"Staged plan tag {plan['tag']!r} differs from expected {plugins_tag!r}")
    if plan.get("catalogRef") and plan["catalogRef"] != catalog_ref:
        raise ValueError(f"Staged plan catalogRef {plan['catalogRef']!r} differs from expected {catalog_ref!r}")
    planned = plan.get("plugins", [])
    if not planned:
        print("No first-party plugins have pending version updates.")
        return

    assets = staged / "assets"
    expected_names = {item["assetName"] for item in planned}
    if not assets.is_dir() or {p.name for p in assets.iterdir()} != expected_names:
        raise ValueError(f"Unexpected assets for {plugins_tag}")
    asset_paths = [assets / item["assetName"] for item in sorted(planned, key=lambda p: p["id"])]
    tag_map = {item["id"]: item.get("releaseTag", plugins_tag) for item in planned}

    current_head = publication.branch_head(catalog_ref, cwd=deps.ROOT)
    current_dir = publication.export_index(current_head, work / "catalog-current", cwd=deps.ROOT) if current_head else None
    candidate_dir = staged / "catalog"
    proposed_doc = _read_index(candidate_dir, deps.OFFICIAL, manifest_format=resolved_format)
    if resolved_format == MANIFEST_FORMAT_DECLARATIVE and current_head is None:
        proposed_ids = {pkg["id"] for pkg in proposed_doc.get("packages", [])}
        missing_ids = [pid for pid in ALL_PLUGIN_IDS if pid not in proposed_ids]
        if missing_ids:
            raise ValueError(
                f"Initial {catalog_ref} publication must include all first-party plugins "
                f"(missing: {', '.join(missing_ids)}); run target {deps.PLUGINS_TARGET!r} "
                f"with manifest_format={MANIFEST_FORMAT_DECLARATIVE!r} first."
            )
    planned_entries = {item["id"]: next(p for p in proposed_doc["packages"] if p["id"] == item["id"]) for item in planned}
    synced_mirrors = (
        deps._compat_catalog_github_mirrors(work, public_key=deps.OFFICIAL)
        if resolved_format == MANIFEST_FORMAT_DECLARATIVE
        else None
    )

    already_published = False
    if current_head != (plan.get("baseCatalog") or None):
        if current_dir is not None:
            current_doc = _read_index(current_dir, deps.OFFICIAL, manifest_format=resolved_format)
            current_by_id = {p["id"]: p for p in current_doc["packages"]}
            mirrors_match = synced_mirrors is None or current_doc.get("githubMirrors") == synced_mirrors
            if mirrors_match and all(current_by_id.get(pid) == entry for pid, entry in planned_entries.items()):
                already_published = True
        if not already_published:
            raise ValueError("CATALOG_BASE_CHANGED: catalog advanced; re-run Release workflow")
        verify_batch_assets(
            candidate=candidate_dir,
            assets=asset_paths,
            tag=tag_map,
            public_key=deps.OFFICIAL,
            manifest_format=resolved_format,
        )
    else:
        verify_batch_candidate(
            current=current_dir,
            candidate=candidate_dir,
            assets=asset_paths,
            tag=tag_map,
            public_key=deps.OFFICIAL,
            manifest_format=resolved_format,
            github_mirrors=synced_mirrors,
        )
        if current_dir is not None and _read_index(current_dir, deps.OFFICIAL, manifest_format=resolved_format) == proposed_doc:
            already_published = True

    rolling_items = [item for item in planned if item.get("releaseTag", plugins_tag) == plugins_tag]
    rolling_version_items = [item for item in rolling_items if not item.get("policyOnly")]
    rolling_asset_paths = [assets / item["assetName"] for item in sorted(rolling_version_items, key=lambda p: p["id"])]
    existing = None
    existing_body = ""
    body = ""
    if rolling_version_items:
        existing = deps.existing_release(plugins_tag)
        existing_body = (existing or {}).get("body") or ""
        body = deps.render_plugins_release_body(proposed_doc, existing_body, rolling_version_items, commit, source_root=deps.ROOT)
        if existing is None:
            deps.ensure_source_tag(deps.ROOT, plugins_tag, commit, allow_existing_move=True)
            deps.output(
                "gh", "release", "create", plugins_tag, "-R", deps.REPOSITORY, "--verify-tag", "--target", commit,
                "--latest=false", "--prerelease=false", "--title", plugins_title, "--notes", body, *rolling_asset_paths,
            )
        else:
            existing_by_name = {a["name"]: a for a in existing.get("assets", [])}
            missing: list[Path] = []
            for path in rolling_asset_paths:
                item = existing_by_name.get(path.name)
                if item is None:
                    missing.append(path)
                    continue
                if item["state"].lower() != "uploaded" or item["digest"] != "sha256:" + sha256_digest(path):
                    raise ValueError(f"Existing {plugins_tag} attachment differs from the signed run: {path.name}")
            if missing:
                deps.output("gh", "release", "upload", plugins_tag, "-R", deps.REPOSITORY, *missing)
            if existing.get("isDraft"):
                deps.output(
                    "gh", "release", "edit", plugins_tag, "-R", deps.REPOSITORY,
                    "--draft=false", "--latest=false", "--prerelease=false",
                )

    assets_by_tag: dict[str, list[Path]] = {}
    for item in planned:
        rel_tag = item.get("releaseTag", plugins_tag)
        assets_by_tag.setdefault(rel_tag, []).append(assets / item["assetName"])
    for idx, (rel_tag, paths) in enumerate(sorted(assets_by_tag.items())):
        confirm_dir = work / f"confirm-{idx}"
        confirm_dir.mkdir()
        for path in paths:
            shutil.copyfile(path, confirm_dir / path.name)
        publication.confirm_public_assets(deps.REPOSITORY, rel_tag, confirm_dir)

    if not already_published:
        summary = ", ".join(f"{item['id']} {item['version']}" for item in planned)
        publication.promote_catalog(
            candidate_dir,
            current_head,
            deps.OFFICIAL,
            f"Publish {summary}",
            repo_dir=deps.ROOT,
            catalog_ref=catalog_ref,
            manifest_format=resolved_format,
        )

    if rolling_version_items:
        refreshed_head = publication.branch_head(catalog_ref, cwd=deps.ROOT)
        active_doc = _read_index(
            publication.export_index(refreshed_head, work / "catalog-after", cwd=deps.ROOT),
            deps.OFFICIAL,
            manifest_format=resolved_format,
        ) if refreshed_head else proposed_doc
        active_by_id = {pkg["id"]: pkg.get("assetName") or f"{pkg['id']}-{pkg['version']}.mihub"
                        for pkg in active_doc.get("packages", [])}
        latest_release = deps.existing_release(plugins_tag)
        if latest_release is not None:
            asset_names = [a["name"] for a in latest_release.get("assets", []) if a["state"].lower() == "uploaded"]
            for obsolete in deps.select_obsolete_plugin_assets(asset_names, active_by_id, keep=PLUGINS_KEEP_VERSIONS):
                try:
                    deps.output("gh", "release", "delete-asset", plugins_tag, obsolete, "-R", deps.REPOSITORY, "--yes")
                except RuntimeError as exc:
                    print(f"Warning: failed to prune obsolete asset {obsolete}: {exc}", file=sys.stderr)
            final_body = deps.render_plugins_release_body(active_doc, existing_body, rolling_version_items, commit, source_root=deps.ROOT)
            if existing is not None or final_body != body:
                deps.output(
                    "gh", "release", "edit", plugins_tag, "-R", deps.REPOSITORY,
                    "--title", plugins_title, "--notes", final_body,
                )
    print(f"Published {plugins_tag} ({len(planned)} plugin(s), {resolved_format})")


def publish(
    deps: Any,
    target: str,
    commit: str,
    staged: Path,
    work: Path,
    *,
    manifest_format: str | None = None,
) -> None:
    if target == deps.PLUGINS_TARGET or target in ALL_PLUGIN_IDS:
        _publish_plugins(deps, commit, staged, work, manifest_format=manifest_format)
        return

    tag, names, title, notes = deps.release_info(target, commit)
    assets = staged / "assets"
    release = deps.existing_release(tag)
    deps.check_draft_source(tag, release, commit)
    if target == "hub":
        names.extend(publication.retained_hub_assets(release))
    if {p.name for p in assets.iterdir()} != set(names):
        raise ValueError(f"Unexpected assets for {tag}")
    public = bool(release and not release["isDraft"])

    if target == "hub":
        publication.verify_bootstrap(assets, tag[1:], deps.OFFICIAL)
        stable_dir = staged / "stable"
        publication.verify_stable_files(
            tag[1:], assets / publication.BOOTSTRAP,
            stable_dir / publication.MANIFEST_NAME, stable_dir / publication.SIGNATURE_NAME, deps.OFFICIAL,
        )
    elif target == deps.SDK_TARGET:
        minimum = (deps.ROOT / sdk.MIN_HUB_PATH).read_text(encoding="ascii").strip()
        sdk.verify_release(assets, tag.removeprefix("sdk-v"), minimum, deps.OFFICIAL)
    elif target == deps.COMPANION_TARGET:
        verify_companion_release(release_dir=assets, public_key=deps.OFFICIAL)

    deps.ensure_source_tag(deps.ROOT, tag, commit)
    if target == deps.SDK_TARGET:
        # deps.ensure_source_tag just fetched refs/tags/<tag> and checked its commit.
        sdk.check_release_source(deps.ROOT, "FETCH_HEAD", tag.removeprefix("sdk-v"))
    existing_assets = (release or {}).get("assets", [])
    for item in existing_assets:
        name = item["name"]
        if (name not in names or item["state"].lower() != "uploaded"
                or item["digest"] != "sha256:" + sha256_digest(assets / name)):
            raise ValueError(f"Existing {tag} attachment differs from the signed run: {name}")
    if len(existing_assets) != len(names):
        deps.stage_assets(tag, commit, release, [assets / n for n in names], title, notes)

    if not public:
        if target == "hub":
            publication.check_hub_publication(deps.REPOSITORY, tag[1:], deps.OFFICIAL)
        deps.output(
            "gh", "release", "edit", tag, "-R", deps.REPOSITORY, "--verify-tag",
            "--draft=false", "--prerelease=false",
            "--latest=true" if target == "hub" else "--latest=false",
        )

    publication.confirm_public_assets(deps.REPOSITORY, tag, assets)
    if target == "hub":
        publication.promote_stable(staged / "stable", deps.OFFICIAL, deps.REPOSITORY)
    print(f"Published {tag}")

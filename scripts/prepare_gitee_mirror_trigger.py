#!/usr/bin/env python3
"""Coordinate zero-secret Gitee Go attachment pulls and finalize Gitee mirror branches."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from hub.manifest import load_verified_catalog
from hub.signing import sha256_digest
from scripts import mirror_gitee_release as mirror_release
from scripts import mirror_gitee_repository as mirror_repo


SCRIPTS_STUB_INIT = b'"""Gitee mirror fetch scripts."""\n'
BUNDLED_SCRIPT_FILES = (
    "mirror_gitee_release.py",
    "gitee_go_fetch.py",
)


def _normalize_release(release, *, asset_filter=None):
    assets = mirror_release.github_assets(release)
    normalized_assets = []
    for name in sorted(assets):
        if asset_filter is not None and name not in asset_filter:
            continue
        asset = assets[name]
        normalized_assets.append({
            "name": asset["name"],
            "size": asset["size"],
            "digest": asset["digest"],
            "state": asset["state"],
            "browser_download_url": asset["browser_download_url"],
        })
    return {
        "id": release.get("id"),
        "tag_name": release["tag_name"],
        "name": release.get("name") or release["tag_name"],
        "body": release.get("body") or "",
        "prerelease": bool(release.get("prerelease")),
        "published_at": release.get("published_at") or "",
        "_prefetched_assets": True,
        "assets": normalized_assets,
    }


def _collect_releases(tag, required_tags):
    published = [
        r for r in mirror_release.pages(f"{mirror_release.GITHUB}/releases")
        if not r.get("draft")
    ]
    by_tag = {r["tag_name"]: r for r in published if r.get("tag_name")}
    if tag:
        wanted = set(required_tags) | {tag}
        for missing_tag in sorted(wanted - set(by_tag)):
            by_tag[missing_tag] = mirror_release.github_release(missing_tag)
        selected = [by_tag[t] for t in wanted]
    else:
        for missing_tag in sorted(required_tags - set(by_tag)):
            by_tag[missing_tag] = mirror_release.github_release(missing_tag)
        selected = list(by_tag.values())
    selected.sort(key=lambda r: (r.get("published_at") or "", r.get("tag_name") or ""))
    return [_normalize_release(rel) for rel in selected]


def _verify_github_catalog(repo, catalog_commit, temp_dir):
    cat_dir = temp_dir / "catalog"
    cat_dir.mkdir(parents=True, exist_ok=True)
    for name, meta in mirror_repo.entries(repo, catalog_commit):
        if (not meta.startswith(b"100644 blob ") or name not in {"catalog.json", "catalog.json.sig"}
                and not re.fullmatch(r"icons/[a-z0-9][a-z0-9-]{2,39}\.png", name)):
            raise ValueError(f"Unexpected catalog file: {name}")
        blob_sha = meta.split()[2].decode("ascii")
        target = cat_dir / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(mirror_repo.git(repo, "cat-file", "blob", blob_sha))
    catalog = load_verified_catalog(cat_dir, mirror_repo.PUBLIC_KEY)
    icons = set()
    tags = set()
    for pkg in catalog["packages"]:
        icon = f"icons/{pkg['id']}.png"
        if pkg.get("icon") != icon or sha256_digest(cat_dir / icon) != pkg["iconSha256"]:
            raise ValueError(f"Invalid signed catalog icon: {icon}")
        icons.add(cat_dir / icon)
        if pkg.get("releaseTag"):
            tags.add(pkg["releaseTag"])
    if set((cat_dir / "icons").glob("*")) != icons:
        raise ValueError("Catalog contains undeclared icons")
    return tags


def render_gitee_go_workflow(pending_releases):
    lines = [
        'version: "1.0"',
        "name: mirror-sync",
        'displayName: "Gitee Release Mirror Sync"',
        "triggers:",
        "  trigger: auto",
        "  push:",
        "    branches:",
        "      prefix: []",
        "      precise:",
        "        - mirror-sync",
        "      include: []",
        "stages:",
        "  - name: sync",
        '    displayName: "拉取 GitHub 附件并上传到 Gitee Release"',
        "    strategy: naturally",
        "    trigger: auto",
        "    executor:",
        "      - gitee",
        "    steps:",
        "      - step: build@python",
        "        name: fetch_assets",
        '        displayName: "拉取并校验 GitHub Release 附件"',
        '        pythonVersion: "3.9"',
        "        commands:",
        "          - python3 -u scripts/gitee_go_fetch.py",
        "        artifacts:",
        "          - name: RELEASE_ASSETS",
        "            path:",
        "              - ./release-assets",
        "            type: .tar.gz",
    ]
    prev_step = "fetch_assets"
    for idx, rel in enumerate(pending_releases):
        assets = rel.get("assets") or []
        if not assets:
            continue
        tag = rel["tag_name"]
        title = rel.get("name") or tag
        step_name = f"release_{idx}"
        desc = f"GitHub release mirror sync for {tag}"
        prerelease = "true" if rel.get("prerelease") else "false"
        asset_paths = [f"./release-assets/{tag}/{asset['name']}" for asset in assets]
        lines.extend([
            "      - step: release@gitee",
            f"        name: {step_name}",
            f"        displayName: {json.dumps(f'上传 Gitee Release {tag}', ensure_ascii=False)}",
            f"        releaseName: {json.dumps(title, ensure_ascii=False)}",
            f"        description: {json.dumps(desc, ensure_ascii=False)}",
            f"        tagName: {json.dumps(tag, ensure_ascii=False)}",
            "        upstreamArtifact:",
            "          - RELEASE_ASSETS",
            "        assertFiles:",
            *[f"          - {json.dumps(p, ensure_ascii=False)}" for p in asset_paths],
            f"        prerelease: {prerelease}",
            "        allowUpdate: true",
            f"        dependsOn: {prev_step}",
        ])
        prev_step = step_name

    lines.extend([
        "strategy:",
        '  retry: "0"',
        "  timeout: 15",
        "  cloneDepth: 1",
        "",
    ])
    return "\n".join(lines).encode("utf-8")


def _add_tree_blob(entries_buf, repo, rel_path, payload):
    if rel_path.endswith(".pem") or b"PRIVATE KEY-----" in payload:
        raise ValueError(f"Refusing to stage sensitive file into mirror-sync: {rel_path}")
    blob = mirror_repo.git(repo, "hash-object", "-w", "--stdin", data=payload).strip()
    entries_buf.extend(b"100644 blob " + blob + b"\t" + rel_path.encode("utf-8") + b"\0")


def _notify_webhook(webhook_url, payload_dict):
    parsed = urlsplit(webhook_url)
    if (parsed.scheme != "https" or not parsed.netloc
            or parsed.username is not None or parsed.password is not None):
        raise ValueError("GITEE_GO_TRIGGER_URL must be an HTTPS URL without embedded credentials.")
    body = json.dumps(payload_dict, separators=(",", ":")).encode("utf-8")
    req = Request(
        webhook_url,
        method="POST",
        data=body,
        headers={
            "User-Agent": mirror_release.HEADERS["User-Agent"],
            "Content-Type": "application/json",
        },
    )
    try:
        with mirror_release.API.open(req, timeout=15) as response:
            status = getattr(response, "status", 200)
            print(f"Triggered Gitee Go webhook notification (HTTP {status})", flush=True)
    except (HTTPError, URLError, OSError) as exc:
        if isinstance(exc, HTTPError):
            status = f"HTTP {exc.code}"
            exc.close()
        else:
            status = type(exc).__name__
        print(
            f"Warning: optional GITEE_GO_TRIGGER_URL POST failed ({status}); "
            "mirror-sync branch push already triggers Gitee Go.",
            file=sys.stderr,
            flush=True,
        )


def _wait_for_gitee_uploads(pending_releases, release_ids, *, token, poll_interval, wait_timeout):
    expected = {
        rel["tag_name"]: (release_ids[rel["tag_name"]], {asset["name"]: asset for asset in rel["assets"]})
        for rel in pending_releases
        if rel.get("assets")
    }
    if not expected:
        return
    deadline = time.monotonic() + wait_timeout
    while True:
        remaining = []
        for tag, (rid, assets) in expected.items():
            remote = mirror_release.gitee_attachments(rid, token=token)
            for name, asset in assets.items():
                dest = remote.get(name)
                if dest is None:
                    remaining.append(f"{tag}/{name}")
                    continue
                path = f"/releases/download/{tag}/{name}"
                if dest.get("name") != name or dest.get("size") != asset["size"]:
                    raise mirror_release.MirrorError(
                        f"{tag}/{name}: Gitee name or size differs; refusing to overwrite it."
                    )
                if dest.get("browser_download_url") != mirror_release.MIRROR + path:
                    raise mirror_release.MirrorError(
                        f"{tag}/{name}: Gitee did not preserve the public download path."
                    )
        if not remaining:
            print(f"All {len(expected)} pending Gitee release(s) uploaded via Gitee Go.", flush=True)
            return
        now = time.monotonic()
        if now >= deadline:
            preview = ", ".join(remaining[:5])
            raise mirror_release.MirrorError(
                f"Timed out waiting for Gitee Go to upload {preview}. Inspect {mirror_repo.GITEE}/gitee_go"
            )
        print(
            f"Waiting for Gitee Go upload ({len(remaining)} attachment(s) pending, e.g. {remaining[0]})...",
            flush=True,
        )
        time.sleep(min(poll_interval, max(0.05, deadline - now)))


def _write_summary(summary_path, *, request_id, target_branch, commit_sha, tag,
                   target_count, pending_tags, check, no_wait):
    if not summary_path:
        return
    repo_url = mirror_repo.GITEE
    lines = [
        "### Gitee Mirror Sync Summary",
        "",
        f"- **Mode**: `{'check-only' if check else ('trigger-only' if no_wait else 'gitee-go-hybrid')}`",
        f"- **Request ID**: `{request_id}`",
        f"- **Target Scope**: `{tag or 'all published releases'}` ({target_count} release(s) checked)",
        f"- **Gitee Go Uploads**: {len(pending_tags)} release(s)"
        + (f" (`{', '.join(pending_tags)}`)" if pending_tags else " (all attachments already present)"),
        f"- **Trigger Branch**: `{target_branch}` ({f'`{commit_sha}`' if commit_sha else 'not pushed'})",
        f"- **Gitee Go Pipelines**: {repo_url}/gitee_go",
        f"- **Gitee Releases**: {repo_url}/releases",
        "",
    ]
    with Path(summary_path).open("a", encoding="utf-8") as handle:
        handle.write("\n".join(lines))


def prepare_and_push(*, tag="", target_branch="mirror-sync", check=False, no_wait=False,
                     force_trigger=False, poll_interval=10.0, wait_timeout=600.0,
                     summary_out=None, webhook_url=None):
    token = None if check else mirror_release.resolve_gitee_token()
    if not check and not token:
        raise mirror_release.MirrorError("Set GITEE_TOKEN or XMHUB_MIRROR_TOKEN to sync Gitee releases.")
    mirrors = mirror_release.configured_github_mirrors()

    run_id = os.getenv("GITHUB_RUN_ID") or "local"
    attempt = os.getenv("GITHUB_RUN_ATTEMPT") or "1"
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    request_id = f"{ts}-{run_id}-{attempt}-{uuid4().hex[:8]}"

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        work = tmp_path / "repo.git"
        work.mkdir()
        mirror_repo.git(work, "init", "--bare", "--quiet")

        github_remote = mirror_repo.GITHUB + ".git"
        gitee_remote = mirror_repo.GITEE + ".git"

        main_sha = mirror_repo.fetch(work, github_remote, "main")
        catalog_sha = mirror_repo.fetch(work, github_remote, "catalog")
        has_hub_stable = bool(mirror_repo.head(work, github_remote, "hub-stable"))
        hub_stable_sha = mirror_repo.fetch(work, github_remote, "hub-stable") if has_hub_stable else None

        required_tags = _verify_github_catalog(work, catalog_sha, tmp_path / "verify")
        if hub_stable_sha:
            stable_verify_dir = tmp_path / "verify-stable"
            stable_verify_dir.mkdir()
            stable_manifest = mirror_repo.read_stable_manifest(work, hub_stable_sha, stable_verify_dir)
            required_tags.add(stable_manifest["releaseTag"])

        if mirror_repo.head(work, github_remote, "main") != main_sha:
            raise RuntimeError("GitHub main advanced during snapshot preparation. Retry.")
        if mirror_repo.head(work, github_remote, "catalog") != catalog_sha:
            raise RuntimeError("GitHub catalog advanced during snapshot preparation. Retry.")
        if (mirror_repo.head(work, github_remote, "hub-stable") or None) != hub_stable_sha:
            raise RuntimeError("GitHub hub-stable advanced during snapshot preparation. Retry.")

        if not check and not mirror_repo.head(work, gitee_remote, "main"):
            mirror_repo.sync(work, "main", check=False, token=token)

        target_releases = _collect_releases(tag, required_tags)
        existing = mirror_release.gitee_releases_by_tag(token=token)
        gitee_release_ids = {}
        pending_releases = []

        for rel in target_releases:
            r_tag = rel["tag_name"]
            assets = mirror_release.github_assets(rel)
            g_rel = existing.get(r_tag)
            if g_rel is None:
                missing_names = set(assets.keys())
                if not check:
                    body = (rel["body"] or f"GitHub release: https://github.com/{mirror_release.PROJECT}/releases/tag/{r_tag}").rstrip()
                    g_rel = mirror_release.release_form(rel, body, token)
                    if g_rel.get("tag_name") != r_tag:
                        raise mirror_release.MirrorError(f"{r_tag}: unexpected release creation response.")
            else:
                remote_att = mirror_release.gitee_attachments(g_rel["id"], token=token)
                missing_names = {name for name in assets if name not in remote_att}

            if g_rel is not None:
                gitee_release_ids[r_tag] = int(g_rel["id"])
            if missing_names:
                pending_releases.append(_normalize_release(rel, asset_filter=missing_names))

        commit_sha = None
        if pending_releases or force_trigger:
            manifest = {
                "schemaVersion": 1,
                "repository": mirror_release.PROJECT,
                "requestId": request_id,
                "requestedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "targetTag": tag or None,
                "githubMirrors": mirrors,
                "releases": pending_releases,
            }
            manifest_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            workflow_bytes = render_gitee_go_workflow(pending_releases)

            mirror_repo.git(work, "read-tree", "--empty")
            tree_entries = bytearray()
            _add_tree_blob(tree_entries, work, ".workflow/mirror-sync.yml", workflow_bytes)
            _add_tree_blob(tree_entries, work, "scripts/__init__.py", SCRIPTS_STUB_INIT)
            for name in BUNDLED_SCRIPT_FILES:
                _add_tree_blob(tree_entries, work, f"scripts/{name}", (ROOT / "scripts" / name).read_bytes())
            _add_tree_blob(tree_entries, work, "sync-payload/sync-request.json", manifest_bytes)
            mirror_repo.git(work, "update-index", "-z", "--index-info", data=bytes(tree_entries))
            tree_sha = mirror_repo.git(work, "write-tree").decode("ascii").strip()

            if not check:
                parent = (
                    mirror_repo.fetch(work, gitee_remote, target_branch)
                    if mirror_repo.head(work, gitee_remote, target_branch)
                    else None
                )
                parents = ["-p", parent] if parent else []
                commit_sha = mirror_repo.git(
                    work,
                    "-c", "user.name=Plugin Hub Releases",
                    "-c", "user.email=release@users.noreply.github.com",
                    "-c", "commit.gpgSign=false",
                    "commit-tree", tree_sha, *parents,
                    "-m", f"Mirror sync {request_id}",
                ).decode("ascii").strip()
                mirror_repo.git(work, "push", gitee_remote, f"{commit_sha}:refs/heads/{target_branch}", push=True)
                print(
                    f"Pushed Gitee {target_branch} trigger commit {commit_sha} "
                    f"({len(pending_releases)} pending release(s), request {request_id})",
                    flush=True,
                )
                if webhook_url:
                    _notify_webhook(webhook_url, {
                        "repository": mirror_release.PROJECT,
                        "branch": target_branch,
                        "commit": commit_sha,
                        "requestId": request_id,
                        "tag": tag or "",
                    })
            else:
                print(f"Verified mirror-sync trigger tree {tree_sha} (request {request_id})", flush=True)
        else:
            print("All target Gitee attachments already exist; skipping mirror-sync trigger push.", flush=True)

        if pending_releases and not check and not no_wait:
            _wait_for_gitee_uploads(
                pending_releases,
                gitee_release_ids,
                token=token,
                poll_interval=poll_interval,
                wait_timeout=wait_timeout,
            )

        if not check and not no_wait:
            verified_inventory = mirror_release.sync_releases(target_releases, token=token)
            source_releases = {r["tag_name"]: r for r in target_releases}
            for branch in ("catalog", "hub-stable", "main"):
                mirror_repo.sync(
                    work,
                    branch,
                    check=False,
                    verified_inventory=verified_inventory,
                    source_releases=source_releases,
                    token=token,
                )

        pending_tags = [r["tag_name"] for r in pending_releases]
        _write_summary(
            summary_out,
            request_id=request_id,
            target_branch=target_branch,
            commit_sha=commit_sha,
            tag=tag,
            target_count=len(target_releases),
            pending_tags=pending_tags,
            check=check,
            no_wait=no_wait,
        )
        return {
            "requestId": request_id,
            "commit": commit_sha,
            "releaseCount": len(target_releases),
            "pendingTags": pending_tags,
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", default="", help="Specific published GitHub release tag to prioritize")
    parser.add_argument("--branch", default="mirror-sync", help="Target Gitee trigger branch")
    parser.add_argument("--check", action="store_true", help="Verify snapshot without pushing to Gitee")
    parser.add_argument("--no-wait", action="store_true", help="Push trigger commit without polling Gitee uploads")
    parser.add_argument("--force-trigger", action="store_true", help="Push mirror-sync even if no attachments are missing")
    parser.add_argument("--poll-interval", type=float, default=10.0, help="Seconds between Gitee attachment polls")
    parser.add_argument("--wait-timeout", type=float, default=600.0, help="Max seconds to wait for Gitee Go upload")
    parser.add_argument("--summary-out", default=os.getenv("GITHUB_STEP_SUMMARY", ""),
                        help="Optional Markdown summary output file")
    parser.add_argument("--webhook-url", default=os.getenv("GITEE_GO_TRIGGER_URL", ""),
                        help="Optional HTTPS webhook URL to notify after pushing mirror-sync")
    args = parser.parse_args()
    prepare_and_push(
        tag=args.tag.strip(),
        target_branch=args.branch.strip(),
        check=args.check,
        no_wait=args.no_wait,
        force_trigger=args.force_trigger,
        poll_interval=args.poll_interval,
        wait_timeout=args.wait_timeout,
        summary_out=args.summary_out.strip() or None,
        webhook_url=args.webhook_url.strip() or None,
    )


if __name__ == "__main__":
    try:
        main()
    except (mirror_release.MirrorError, OSError, ValueError, RuntimeError) as exc:
        sys.exit(str(exc))

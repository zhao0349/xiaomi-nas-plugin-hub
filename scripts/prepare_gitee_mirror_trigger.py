#!/usr/bin/env python3
"""Publish an atomic mirror-sync snapshot on Gitee to trigger Gitee Go domestic pulls."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
import tempfile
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


PIPELINE_TEMPLATE = ROOT / "scripts" / "gitee_go_pipeline.yml"
HUB_STUB_INIT = b'"""Minimal Hub verification subset for Gitee Go mirror sync."""\n'
SCRIPTS_STUB_INIT = b'"""Gitee mirror sync scripts."""\n'
BUNDLED_HUB_FILES = (
    "VERSION",
    "manifest.py",
    "signing.py",
    "stable_release.py",
    "version.py",
)
BUNDLED_SCRIPT_FILES = (
    "mirror_gitee_release.py",
    "mirror_gitee_repository.py",
    "gitee_go_sync.py",
)


def _normalize_release(release):
    assets = mirror_release.github_assets(release)
    normalized_assets = []
    for name in sorted(assets):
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


def _stage_branch_blobs(repo, commit, branch, filter_fn, out_dir):
    out_dir.mkdir(parents=True, exist_ok=True)
    files = {}
    for name, meta in mirror_repo.entries(repo, commit):
        if not filter_fn(name):
            continue
        if not meta.startswith(b"100644 blob "):
            raise ValueError(f"Unexpected {branch} file type: {name}")
        blob_sha = meta.split()[2].decode("ascii")
        payload = mirror_repo.git(repo, "cat-file", "blob", blob_sha)
        target = out_dir / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
        files[name] = payload
    return files


def _verify_staged_catalog(catalog_dir):
    catalog = load_verified_catalog(catalog_dir, mirror_repo.PUBLIC_KEY)
    icons = set()
    tags = set()
    for pkg in catalog["packages"]:
        icon = f"icons/{pkg['id']}.png"
        if pkg.get("icon") != icon or sha256_digest(catalog_dir / icon) != pkg["iconSha256"]:
            raise ValueError(f"Invalid signed catalog icon: {icon}")
        icons.add(catalog_dir / icon)
        if pkg.get("releaseTag"):
            tags.add(pkg["releaseTag"])
    if set((catalog_dir / "icons").glob("*")) != icons:
        raise ValueError("Catalog contains undeclared icons")
    return catalog, tags


def _add_tree_blob(entries_buf, repo, rel_path, payload):
    if rel_path.endswith(".pem") and rel_path != ".github/release-signing.pub":
        raise ValueError(f"Refusing to stage unexpected PEM file into mirror-sync: {rel_path}")
    if b"PRIVATE KEY-----" in payload:
        raise ValueError(f"Refusing to stage private key material into mirror-sync: {rel_path}")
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


def _write_summary(summary_path, *, request_id, target_branch, commit_sha, tag, releases, check):
    if not summary_path:
        return
    repo_url = mirror_repo.GITEE
    lines = [
        "### Gitee Mirror Trigger Summary",
        "",
        f"- **Mode**: `{'check-only' if check else 'trigger-gitee'}`",
        f"- **Request ID**: `{request_id}`",
        f"- **Target Scope**: `{tag or 'all published releases'}` ({len(releases)} release(s) in manifest)",
        f"- **Trigger Branch**: `{target_branch}` ({f'`{commit_sha}`' if commit_sha else 'not pushed (--check)'})",
        f"- **Gitee Go Pipelines**: {repo_url}/gitee_go",
        f"- **Gitee Releases**: {repo_url}/releases",
        "",
    ]
    with Path(summary_path).open("a", encoding="utf-8") as handle:
        handle.write("\n".join(lines))


def prepare_and_push(*, tag="", target_branch="mirror-sync", check=False,
                     summary_out=None, webhook_url=None):
    token = None if check else mirror_release.resolve_gitee_token()
    if not check and not token:
        raise mirror_release.MirrorError("Set GITEE_TOKEN or XMHUB_MIRROR_TOKEN to push mirror-sync.")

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

        stage = tmp_path / "payload"
        _stage_branch_blobs(
            work, main_sha, "main",
            lambda name: name == "README.md" or mirror_repo.license_file(name),
            stage / "branches" / "main",
        )
        _stage_branch_blobs(
            work, catalog_sha, "catalog",
            lambda name: name in {"catalog.json", "catalog.json.sig"}
            or bool(re.fullmatch(r"icons/[a-z0-9][a-z0-9-]{2,39}\.png", name)),
            stage / "branches" / "catalog",
        )
        _, required_tags = _verify_staged_catalog(stage / "branches" / "catalog")

        if hub_stable_sha:
            stable_dir = stage / "branches" / "hub-stable"
            _stage_branch_blobs(
                work, hub_stable_sha, "hub-stable",
                lambda name: True,
                stable_dir,
            )
            verify_stable_dir = tmp_path / "verify-stable"
            verify_stable_dir.mkdir()
            stable_manifest = mirror_repo.read_stable_manifest(work, hub_stable_sha, verify_stable_dir)
            required_tags.add(stable_manifest["releaseTag"])

        # Re-check source branch heads so we never emit a mismatched snapshot.
        if mirror_repo.head(work, github_remote, "main") != main_sha:
            raise RuntimeError("GitHub main advanced during snapshot preparation. Retry.")
        if mirror_repo.head(work, github_remote, "catalog") != catalog_sha:
            raise RuntimeError("GitHub catalog advanced during snapshot preparation. Retry.")
        if (mirror_repo.head(work, github_remote, "hub-stable") or None) != hub_stable_sha:
            raise RuntimeError("GitHub hub-stable advanced during snapshot preparation. Retry.")

        releases = _collect_releases(tag, required_tags)
        manifest = {
            "schemaVersion": 1,
            "repository": mirror_release.PROJECT,
            "requestId": request_id,
            "requestedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "targetTag": tag or None,
            "branches": {
                "main": main_sha,
                "catalog": catalog_sha,
                "hub-stable": hub_stable_sha,
            },
            "releases": releases,
        }
        (stage / "sync-request.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

        # Assemble the minimal mirror-sync branch tree without copying source history.
        mirror_repo.git(work, "read-tree", "--empty")
        tree_entries = bytearray()
        _add_tree_blob(tree_entries, work, ".workflow/mirror-sync.yml", PIPELINE_TEMPLATE.read_bytes())
        _add_tree_blob(tree_entries, work, ".github/release-signing.pub", mirror_repo.PUBLIC_KEY.read_bytes())
        _add_tree_blob(tree_entries, work, "hub/__init__.py", HUB_STUB_INIT)
        for name in BUNDLED_HUB_FILES:
            _add_tree_blob(tree_entries, work, f"hub/{name}", (ROOT / "hub" / name).read_bytes())
        _add_tree_blob(tree_entries, work, "scripts/__init__.py", SCRIPTS_STUB_INIT)
        for name in BUNDLED_SCRIPT_FILES:
            _add_tree_blob(tree_entries, work, f"scripts/{name}", (ROOT / "scripts" / name).read_bytes())

        for item in sorted(stage.rglob("*")):
            if item.is_symlink():
                raise ValueError(f"Unexpected symlink in payload: {item}")
            if item.is_file():
                rel = "sync-payload/" + item.relative_to(stage).as_posix()
                _add_tree_blob(tree_entries, work, rel, item.read_bytes())

        mirror_repo.git(work, "update-index", "-z", "--index-info", data=bytes(tree_entries))
        tree_sha = mirror_repo.git(work, "write-tree").decode("ascii").strip()

        commit_sha = None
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
            print(f"Pushed Gitee {target_branch} trigger commit {commit_sha} (request {request_id})", flush=True)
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

        _write_summary(
            summary_out,
            request_id=request_id,
            target_branch=target_branch,
            commit_sha=commit_sha,
            tag=tag,
            releases=releases,
            check=check,
        )
        return {
            "requestId": request_id,
            "tree": tree_sha,
            "commit": commit_sha,
            "releaseCount": len(releases),
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", default="", help="Specific published GitHub release tag to prioritize")
    parser.add_argument("--branch", default="mirror-sync", help="Target Gitee trigger branch")
    parser.add_argument("--check", action="store_true", help="Verify snapshot without pushing to Gitee")
    parser.add_argument("--summary-out", default=os.getenv("GITHUB_STEP_SUMMARY", ""),
                        help="Optional Markdown summary output file")
    parser.add_argument("--webhook-url", default=os.getenv("GITEE_GO_TRIGGER_URL", ""),
                        help="Optional HTTPS webhook URL to notify after pushing mirror-sync")
    args = parser.parse_args()
    prepare_and_push(
        tag=args.tag.strip(),
        target_branch=args.branch.strip(),
        check=args.check,
        summary_out=args.summary_out.strip() or None,
        webhook_url=args.webhook_url.strip() or None,
    )


if __name__ == "__main__":
    try:
        main()
    except (mirror_release.MirrorError, OSError, ValueError, RuntimeError) as exc:
        sys.exit(str(exc))

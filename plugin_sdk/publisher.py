"""Publish a single-plugin GitHub source from its checked-out, tagged source."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import urllib.request

from hub.manifest import compare_semver, load_verified_catalog
from hub.signing import ensure_signing_key, sha256_digest
from scripts.prepare_catalog_branch import entry_from_asset


def run(*cmd, cwd=None):
    return subprocess.check_output(cmd, cwd=cwd, text=True, encoding="utf-8").strip()


def publish(project, key):
    from .cli import pack, project_manifest, publish_index

    repo = os.environ["GITHUB_REPOSITORY"]
    sha = os.environ["GITHUB_SHA"]
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        raise ValueError("Invalid GitHub repository")
    if run("git", "rev-parse", "HEAD", cwd=project) != sha:
        raise ValueError("The checkout differs from the workflow commit")
    m = project_manifest(project)
    pid, version = m["id"], m["version"]
    tag = f"plugin-{pid}-v{version}"
    remote = f"https://github.com/{repo}.git"
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        signer = work / "signer.pem"
        ensure_signing_key(key, signer)
        if key.resolve().is_relative_to(project.resolve()):
            raise ValueError("Keep the private signing key outside the plugin project")
        checkout = work / "checkout"
        run("git", "init", "--quiet", str(checkout))
        run("git", "remote", "add", "origin", remote, cwd=checkout)
        branch = "refs/heads/catalog"
        current_entry = None
        if run("git", "ls-remote", "--refs", remote, branch):
            run("git", "fetch", "--quiet", "--depth=1", "origin", branch, cwd=checkout)
            run("git", "checkout", "--quiet", "--detach", "FETCH_HEAD", cwd=checkout)
            old = load_verified_catalog(checkout, signer)["packages"]
            if len(old) != 1 or old[0]["id"] != pid:
                raise ValueError("This workflow publishes a single-plugin source")
            current_entry = old[0]
            if compare_semver(version, current_entry["version"]) < 0:
                raise ValueError("The source already offers a newer version")

        ref = "refs/tags/" + tag
        existing = run("git", "ls-remote", "--refs", remote, ref).split()
        if existing and existing[0] != sha:
            raise ValueError(f"{tag} belongs to another commit")
        if not existing:
            run("git", "push", remote, f"{sha}:{ref}", cwd=project)

        query = subprocess.run(["gh", "release", "view", tag, "-R", repo, "--json", "assets,isDraft"],
                               capture_output=True, text=True, encoding="utf-8")
        previous_release = None
        if not query.returncode:
            previous_release = json.loads(query.stdout)
        elif "release not found" not in query.stderr.lower():
            raise ValueError(query.stderr.strip())
        assets = work / "assets"
        assets.mkdir()
        asset = assets / f"{pid}-{version}.mihub"
        if previous_release and previous_release["assets"]:
            names = [a["name"] for a in previous_release["assets"]]
            if names != [asset.name]:
                raise ValueError(f"Existing release {tag} does not contain the expected attachment")
            run("gh", "release", "download", tag, "-R", repo, "--dir", str(assets))
        else:
            if previous_release is not None and not previous_release["isDraft"]:
                raise ValueError(f"Published release {tag} is missing its attachment")
            pack(project, assets, key)
            if previous_release is not None:
                run("gh", "release", "upload", tag, str(asset), "-R", repo)
        entry, _ = entry_from_asset(asset, tag, signer, None, external=True)
        if current_entry is not None and current_entry["version"] == version and entry != current_entry:
            raise ValueError("A published version cannot change its package bytes or identity")
        if not previous_release:
            run("gh", "release", "create", tag, str(asset), "-R", repo, "--verify-tag", "--latest=false",
                "--title", f"{m['name']} {version}", "--notes", f"[安装与使用](https://github.com/{repo}/blob/{sha}/README.md)")
        elif previous_release["isDraft"]:
            run("gh", "release", "edit", tag, "-R", repo, "--draft=false", "--latest=false")
        url = f"https://github.com/{repo}/releases/download/{tag}/{asset.name}"
        download = work / "public.mihub"
        with urllib.request.urlopen(url, timeout=60) as response, download.open("wb") as target:
            shutil.copyfileobj(response, target)
        if sha256_digest(download) != sha256_digest(asset):
            raise ValueError("Public attachment differs from the signed package")
        if current_entry != entry:
            index = work / "catalog"
            publish_index([asset], index, key)
            shutil.copytree(index, checkout, dirs_exist_ok=True)
            run("git", "add", "--", "catalog.json", "catalog.json.sig", "source-public.pem", "icons", cwd=checkout)
            run("git", "-c", "user.name=Plugin releases", "-c", "user.email=release@users.noreply.github.com",
                "commit", "--quiet", "-m", f"Publish {tag}", cwd=checkout)
            run("git", "push", "origin", f"HEAD:{branch}", cwd=checkout)
        print(url)
        print(f"https://raw.githubusercontent.com/{repo}/catalog/catalog.json")

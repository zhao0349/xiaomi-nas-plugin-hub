#!/usr/bin/env python3
"""Update the public Gitee mirror's documentation and signed catalog branches."""

import argparse
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from hub.manifest import load_verified_catalog
from hub.signing import sha256_digest
from scripts.publish_release import REPOSITORY
from scripts.mirror_gitee_release import verified_gitee_assets

GITHUB = f"https://github.com/{REPOSITORY}"
GITEE = f"https://gitee.com/{REPOSITORY}"
PUBLIC_KEY = ROOT / ".github/release-signing.pub"


def git(repo, *args, data=None, push=False):
    env = os.environ.copy()
    token = env.pop("GITEE_TOKEN", None)
    env["GIT_TERMINAL_PROMPT"] = "0"
    options = ["-c", "credential.helper="]
    if push:
        if not token:
            raise ValueError("Publishing to Gitee requires GITEE_TOKEN")
        # The helper is only attached to this HTTPS push. Git never stores the PAT.
        env["GITEE_TOKEN"] = token
        helper = """!f() { if test "$1" = get; then printf '%s\\n' 'username=zhao0349' "password=$GITEE_TOKEN"; fi; }; f"""
        options += ["-c", f"credential.{GITEE}.git.helper={helper}", "-c", "http.followRedirects=false"]
    return subprocess.check_output(["git", "-C", str(repo), *options, *args], input=data, env=env)


def head(repo, remote, branch):
    result = git(repo, "ls-remote", "--refs", remote, f"refs/heads/{branch}").split()
    return result[0].decode("ascii") if result else None


def fetch(repo, remote, branch):
    git(repo, "fetch", "--quiet", "--depth=1", "--no-tags", remote, f"refs/heads/{branch}")
    return git(repo, "rev-parse", "FETCH_HEAD").decode().strip()


def license_file(path):
    if path in {"LICENSE", "COPYING.md", "NOTICE", "NOTICE.txt", "NOTICE.md"}:
        return True
    if path.startswith(("adapters/", "companion/pcbackup/")) and "/licenses/" in path:
        filename = path.rsplit("/", 1)[1]
        return filename.startswith(("LICENSE", "COPYING", "NOTICE")) or filename.endswith((".txt", ".rst", ".md"))
    return path.startswith(("adapters/", "hub/web/assets/")) and "/assets/" in path and path.endswith(".LICENSE.txt")


def mirror_readme(payload):
    original = payload.decode("utf-8")
    newline = "\r\n" if "\r\n" in original else "\n"
    title, rest = original.split(newline, 1)
    notice = (
        f"> **此仓库仅作 Release 镜像**　[在 Gitee 下载发行附件]({GITEE}/releases)。"
        f"[项目源码]({GITHUB})、[问题反馈]({GITHUB}/issues)和[贡献指南]({GITHUB}/blob/main/CONTRIBUTING.md)均在 GitHub。"
    )

    def redirect_link(match):
        url = match[1]
        if url.startswith(("#", "/")) or urlsplit(url).scheme or license_file(urlsplit(url).path):
            return match[0]
        return f"]({GITHUB}/blob/main/{url})"

    return (title + newline * 2 + notice + newline + re.sub(r"\]\(([^\s)]+)\)", redirect_link, rest)).encode("utf-8")


def entries(repo, commit):
    for line in git(repo, "ls-tree", "-rz", commit).split(b"\0"):
        if line:
            meta, name = line.split(b"\t", 1)
            yield name.decode("utf-8"), meta


def main_tree(repo, source):
    git(repo, "read-tree", "--empty")
    selected = bytearray()
    for name, meta in entries(repo, source):
        if name != "README.md" and not license_file(name):
            continue
        if not meta.startswith(b"100644 blob "):
            raise ValueError(f"Unexpected mirror file type: {name}")
        if name == "README.md":
            readme = mirror_readme(git(repo, "cat-file", "blob", meta.split()[2].decode()))
            meta = b"100644 blob " + git(repo, "hash-object", "-w", "--stdin", data=readme).strip()
        selected.extend(meta + b"\t" + name.encode() + b"\0")
    git(repo, "update-index", "-z", "--index-info", data=bytes(selected))
    return git(repo, "write-tree").decode().strip()


def catalog_tree(repo, source, directory):
    # The catalog and signatures come from the catalog ref. Trust the public key
    # in the release workflow's default-branch checkout, never a key on Gitee.
    for name, meta in entries(repo, source):
        if (not meta.startswith(b"100644 blob ") or name not in {"catalog.json", "catalog.json.sig"}
                and not re.fullmatch(r"icons/[a-z0-9][a-z0-9-]{2,39}\.png", name)):
            raise ValueError(f"Unexpected catalog file: {name}")
        path = directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(git(repo, "cat-file", "blob", meta.split()[2].decode()))
    catalog = load_verified_catalog(directory, PUBLIC_KEY)
    icons = set()
    for pkg in catalog["packages"]:
        icon = f"icons/{pkg['id']}.png"
        if pkg.get("icon") != icon or sha256_digest(directory / icon) != pkg["iconSha256"]:
            raise ValueError(f"Invalid signed catalog icon: {icon}")
        icons.add(directory / icon)
        tag, asset = pkg["releaseTag"], pkg["assetName"]
        if verified_gitee_assets(tag).get(asset) != pkg["assetSize"]:
            raise ValueError(f"Gitee does not have the verified release attachment {tag}/{asset}")
    if set((directory / "icons").glob("*")) != icons:
        raise ValueError("Catalog contains undeclared icons")
    return git(repo, "rev-parse", f"{source}^{{tree}}").decode().strip()


def sync(repo, branch, *, check):
    target_ref = f"refs/heads/{branch}"
    # Read the target first. A concurrent newer publisher then wins the
    # non-forced push or causes it to fail instead of being rolled back.
    parent = fetch(repo, GITEE + ".git", branch) if head(repo, GITEE + ".git", branch) else None
    source = fetch(repo, GITHUB + ".git", branch)
    if branch == "main":
        tree = main_tree(repo, source)
    else:
        with tempfile.TemporaryDirectory() as directory:
            tree = catalog_tree(repo, source, Path(directory))
    if head(repo, GITHUB + ".git", branch) != source:
        raise RuntimeError(f"GitHub {branch} advanced during verification. Retry against the new head.")
    if parent and git(repo, "rev-parse", f"{parent}^{{tree}}").decode().strip() == tree:
        print(f"Gitee {branch} already matches GitHub {source}")
        return
    if check:
        print(f"Verified mirror tree {tree} for GitHub {branch} {source}")
        return
    parents = ["-p", parent] if parent else []
    commit = git(repo, "-c", "user.name=Plugin Hub Releases", "-c", "user.email=release@users.noreply.github.com",
                 "-c", "commit.gpgSign=false", "commit-tree", tree, *parents, "-m", f"Mirror {branch} from {source}").decode().strip()
    git(repo, "push", GITEE + ".git", f"{commit}:{target_ref}", push=True)
    print(f"Updated Gitee {branch} to {commit} from GitHub {source}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--branch", choices=("main", "catalog", "all"), default="all")
    parser.add_argument("--check", action="store_true", help="Verify the intended mirror content without pushing")
    options = parser.parse_args()
    with tempfile.TemporaryDirectory() as directory:
        repo = Path(directory)
        git(repo, "init", "--bare", "--quiet")
        for branch in (("main", "catalog") if options.branch == "all" else (options.branch,)):
            sync(repo, branch, check=options.check)


if __name__ == "__main__":
    main()

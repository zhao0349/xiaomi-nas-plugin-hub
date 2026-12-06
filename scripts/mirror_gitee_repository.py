#!/usr/bin/env python3
"""Update the Gitee mirror's documentation and signed distribution branches."""

import argparse
import base64
import contextlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from hub.manifest import load_verified_catalog
from hub import stable_release
from hub.signing import sha256_digest, verify_detached
from scripts.mirror_gitee_release import (
    PROJECT as REPOSITORY,
    check_public,
    github_assets,
    github_release,
    resolve_gitee_token,
    verified_gitee_assets,
)

GITHUB = f"https://github.com/{REPOSITORY}"
GITEE = f"https://gitee.com/{REPOSITORY}"
PUBLIC_KEY = ROOT / ".github/release-signing.pub"
_GIT_CONFIG_ENV_SUPPORTED = None


def git_supports_config_env():
    global _GIT_CONFIG_ENV_SUPPORTED
    if _GIT_CONFIG_ENV_SUPPORTED is None:
        proc = subprocess.run(["git", "--version"], capture_output=True, text=True, check=False)
        match = re.search(r"(\d+)\.(\d+)", proc.stdout or "")
        version = (int(match.group(1)), int(match.group(2))) if match else (0, 0)
        _GIT_CONFIG_ENV_SUPPORTED = version >= (2, 31)
    return _GIT_CONFIG_ENV_SUPPORTED


@contextlib.contextmanager
def _legacy_credential_helper(env, gitee_url, login, token):
    parsed = urlsplit(gitee_url)
    env["XMHUB_GIT_SCHEME"] = parsed.scheme
    env["XMHUB_GIT_HOST"] = parsed.netloc
    env["XMHUB_GIT_LOGIN"] = login
    env["XMHUB_GIT_TOKEN"] = token
    with tempfile.TemporaryDirectory(prefix="xmhub-git-auth-") as tmp:
        helper = Path(tmp) / "askpass.sh"
        helper.write_text(
            "#!/bin/sh\n"
            '[ "$1" = "get" ] || exit 0\n'
            'proto=""\n'
            'host=""\n'
            'while IFS= read -r line; do\n'
            '  case "$line" in\n'
            '    protocol=*) proto=${line#protocol=} ;;\n'
            '    host=*) host=${line#host=} ;;\n'
            '    "") break ;;\n'
            '  esac\n'
            'done\n'
            'if [ "$proto" = "$XMHUB_GIT_SCHEME" ] && [ "$host" = "$XMHUB_GIT_HOST" ]; then\n'
            '  printf "username=%s\\npassword=%s\\n" "$XMHUB_GIT_LOGIN" "$XMHUB_GIT_TOKEN"\n'
            'fi\n',
            encoding="ascii",
            newline="\n",
        )
        helper.chmod(0o700)
        yield str(helper)


def git(repo, *args, data=None, push=False):
    env = os.environ.copy()
    gitee_token = env.pop("GITEE_TOKEN", None)
    mirror_token = env.pop("XMHUB_MIRROR_TOKEN", None)
    token = gitee_token or mirror_token
    env["GIT_TERMINAL_PROMPT"] = "0"
    options = ["-c", "credential.helper="]
    transport = args[0] in {"ls-remote", "fetch", "push"}
    if transport:
        options += ["-c", "http.lowSpeedLimit=1024", "-c", "http.lowSpeedTime=30"]
    auth_ctx = contextlib.nullcontext()
    if push:
        if not token:
            raise ValueError("Publishing to Gitee requires GITEE_TOKEN or XMHUB_MIRROR_TOKEN")
        # Keep the credential off argv, disk, redirects and command traces.
        for key in list(env):
            if key.startswith("GIT_TRACE") or key == "GIT_CURL_VERBOSE":
                env.pop(key)
        login = REPOSITORY.split("/", 1)[0]
        if git_supports_config_env():
            encoded = base64.b64encode(f"{login}:{token}".encode("utf-8")).decode("ascii")
            env["XMHUB_GIT_AUTH"] = f"Authorization: Basic {encoded}"
            options += [f"--config-env=http.{GITEE}.git.extraHeader=XMHUB_GIT_AUTH",
                        "-c", "http.followRedirects=false"]
        else:
            auth_ctx = _legacy_credential_helper(env, GITEE, login, token)

    with auth_ctx as helper:
        if helper is not None:
            options += ["-c", f"credential.helper={helper}", "-c", "http.followRedirects=false"]
        cmd = ["git", "-C", str(repo), *options, *args]
        if not transport:
            return subprocess.check_output(cmd, input=data, env=env)
        for attempt in range(1, 4):
            try:
                return subprocess.check_output(cmd, input=data, env=env, stderr=subprocess.PIPE, timeout=65)
            except subprocess.TimeoutExpired:
                reason = "timed out"
            except subprocess.CalledProcessError as exc:
                error = exc.stderr.decode("utf-8", errors="replace").lower()
                if not any(term in error for term in ("timed out", "timeout", "failed to connect", "could not resolve",
                                                       "connection reset", "early eof", "remote end hung up",
                                                       "http 502", "http 503", "http 504", "error: 502", "error: 503",
                                                       "error: 504", "operation too slow", "tls connection")):
                    raise
                reason = "connection failed"
            if attempt == 3:
                raise RuntimeError(f"git {args[0]} {reason} after {attempt} attempts")
            print(f"git {args[0]} {reason}; retrying ({attempt}/3)", file=sys.stderr, flush=True)
            time.sleep(2 * attempt)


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


def mirror_readme(payload, stable_tag=None):
    original = payload.decode("utf-8")
    newline = "\r\n" if "\r\n" in original else "\n"
    title, rest = original.split(newline, 1)
    stable_link = f"[下载 Hub 稳定版 {stable_tag}]({GITEE}/releases/tag/{stable_tag})　" if stable_tag else ""
    notice = (
        f"> **此仓库仅作 Release 镜像**　{stable_link}[在 Gitee 下载发行附件]({GITEE}/releases)。"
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


def tree_from_directory(repo, source_dir):
    root = Path(source_dir)
    if root.is_symlink() or not root.is_dir():
        raise ValueError(f"Invalid payload directory: {source_dir}")
    git(repo, "read-tree", "--empty")
    selected = bytearray()
    for item in sorted(root.rglob("*")):
        if item.is_symlink():
            raise ValueError(f"Symlinks are not allowed in mirror payload: {item}")
        if not item.is_file():
            continue
        rel = item.relative_to(root).as_posix()
        blob = git(repo, "hash-object", "-w", "--stdin", data=item.read_bytes()).strip()
        selected.extend(b"100644 blob " + blob + b"\t" + rel.encode("utf-8") + b"\0")
    git(repo, "update-index", "-z", "--index-info", data=bytes(selected))
    tree = git(repo, "write-tree").decode().strip()
    return git(
        repo,
        "-c", "user.name=Plugin Hub Releases",
        "-c", "user.email=release@users.noreply.github.com",
        "-c", "commit.gpgSign=false",
        "commit-tree", tree, "-m", "Staged mirror payload",
    ).decode().strip()


def main_tree(repo, source, stable_tag=None):
    git(repo, "read-tree", "--empty")
    selected = bytearray()
    for name, meta in entries(repo, source):
        if name != "README.md" and not license_file(name):
            continue
        if not meta.startswith(b"100644 blob "):
            raise ValueError(f"Unexpected mirror file type: {name}")
        if name == "README.md":
            readme = mirror_readme(git(repo, "cat-file", "blob", meta.split()[2].decode()), stable_tag)
            meta = b"100644 blob " + git(repo, "hash-object", "-w", "--stdin", data=readme).strip()
        selected.extend(meta + b"\t" + name.encode() + b"\0")
    git(repo, "update-index", "-z", "--index-info", data=bytes(selected))
    return git(repo, "write-tree").decode().strip()


def catalog_tree(repo, source, directory, *, verified_inventory=None, token=None):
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
        sizes = verified_inventory.get(tag) if verified_inventory is not None else None
        if sizes is None:
            sizes = verified_gitee_assets(tag, token=token) if token is not None else verified_gitee_assets(tag)
        if sizes.get(asset) != pkg["assetSize"]:
            raise ValueError(f"Gitee does not have the verified release attachment {tag}/{asset}")
    if set((directory / "icons").glob("*")) != icons:
        raise ValueError("Catalog contains undeclared icons")
    return git(repo, "rev-parse", f"{source}^{{tree}}").decode().strip()


def read_stable_manifest(repo, commit, directory):
    expected = {stable_release.MANIFEST_NAME, stable_release.SIGNATURE_NAME}
    files = dict(entries(repo, commit))
    if files.keys() != expected:
        raise ValueError("hub-stable must contain just the Hub release manifest and its signature")
    for name, meta in files.items():
        if not meta.startswith(b"100644 blob "):
            raise ValueError(f"Unexpected hub-stable file type: {name}")
        (directory / name).write_bytes(git(repo, "cat-file", "blob", meta.split()[2].decode()))
    manifest = directory / stable_release.MANIFEST_NAME
    verify_detached(manifest, directory / stable_release.SIGNATURE_NAME, PUBLIC_KEY)
    return stable_release.parse_stable_release(manifest.read_bytes())


def verify_stable_assets(manifest, directory, *, changed, verified_inventory=None, source_releases=None, token=None):
    tag, archive = manifest["releaseTag"], manifest["assetName"]
    release = (source_releases or {}).get(tag)
    if release is None:
        release = github_release(tag)
    if release["prerelease"]:
        raise ValueError(f"Signed Hub release {tag} is marked as a prerelease on GitHub")
    assets = github_assets(release)
    expected = {archive: (manifest["assetSize"], manifest["sha256"])}
    # The original v1.1.0 release predates the independent manifest. Its
    # backfilled pointer still pins the original published archive bytes.
    metadata = {stable_release.MANIFEST_NAME, stable_release.SIGNATURE_NAME}
    if tag != "v1.1.0" or metadata.intersection(assets):
        for name in metadata:
            path = directory / name
            expected[name] = (path.stat().st_size, sha256_digest(path))
    for name, (size, digest) in expected.items():
        item = assets.get(name)
        if not item or item["size"] != size or item["digest"] != "sha256:" + digest:
            raise ValueError(f"GitHub {tag}/{name} does not match the signed Hub release manifest")
    if changed:
        for name in expected:
            check_public(f"{GITEE}/releases/download/{tag}/{name}", assets[name])
    else:
        # A regular plugin release must not re-download the same Hub archive.
        # This receipt binds GitHub digests to the previously verified Gitee attachment IDs.
        sizes = verified_inventory.get(tag) if verified_inventory is not None else None
        if sizes is None:
            kwargs = {}
            if token is not None:
                kwargs["token"] = token
            if source_releases and tag in source_releases:
                kwargs["source_release"] = source_releases[tag]
            sizes = verified_gitee_assets(tag, **kwargs) if kwargs else verified_gitee_assets(tag)
        if any(sizes.get(name) != size for name, (size, _) in expected.items()):
            raise ValueError(f"Gitee attachments do not match the signed Hub release {tag}")


def _build_branch_tree(repo, branch, source, *, parent_tree=None, verified_inventory=None,
                       source_releases=None, token=None):
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        if branch == "main":
            # Link only to a pointer already promoted on Gitee, so a failed
            # release sync leaves users on their last verified Hub download.
            stable_tag = None
            if head(repo, GITEE + ".git", "hub-stable"):
                current = fetch(repo, GITEE + ".git", "hub-stable")
                stable_tag = read_stable_manifest(repo, current, directory)["releaseTag"]
            return main_tree(repo, source, stable_tag)
        if branch == "hub-stable":
            manifest = read_stable_manifest(repo, source, directory)
            tree = git(repo, "rev-parse", f"{source}^{{tree}}").decode().strip()
            verify_stable_assets(
                manifest, directory, changed=tree != parent_tree,
                verified_inventory=verified_inventory, source_releases=source_releases, token=token,
            )
            return tree
        return catalog_tree(repo, source, directory, verified_inventory=verified_inventory, token=token)


def _commit_and_push_branch(repo, branch, tree, parent, parent_tree, source_label, *, check):
    target_ref = f"refs/heads/{branch}"
    if parent_tree == tree:
        print(f"Gitee {branch} already matches GitHub {source_label}")
        return
    if check:
        print(f"Verified mirror tree {tree} for GitHub {branch} {source_label}")
        return
    parents = ["-p", parent] if parent else []
    commit = git(repo, "-c", "user.name=Plugin Hub Releases", "-c", "user.email=release@users.noreply.github.com",
                 "-c", "commit.gpgSign=false", "commit-tree", tree, *parents,
                 "-m", f"Mirror {branch} from {source_label}").decode().strip()
    git(repo, "push", GITEE + ".git", f"{commit}:{target_ref}", push=True)
    print(f"Updated Gitee {branch} to {commit} from GitHub {source_label}")


def sync(repo, branch, *, check, verified_inventory=None, source_releases=None, token=None):
    if branch == "hub-stable" and not head(repo, GITHUB + ".git", branch):
        print("GitHub hub-stable has not been initialized; stable Hub discovery is pending.")
        return
    # Read the target first. A concurrent newer publisher then wins the
    # non-forced push or causes it to fail instead of being rolled back.
    parent = fetch(repo, GITEE + ".git", branch) if head(repo, GITEE + ".git", branch) else None
    source = fetch(repo, GITHUB + ".git", branch)
    parent_tree = git(repo, "rev-parse", f"{parent}^{{tree}}").decode().strip() if parent else None
    tree = _build_branch_tree(
        repo, branch, source, parent_tree=parent_tree,
        verified_inventory=verified_inventory, source_releases=source_releases, token=token,
    )
    if head(repo, GITHUB + ".git", branch) != source:
        raise RuntimeError(f"GitHub {branch} advanced during verification. Retry against the new head.")
    _commit_and_push_branch(repo, branch, tree, parent, parent_tree, source, check=check)


def sync_from_payload(repo, branch, payload_dir, *, verified_inventory=None,
                      source_releases=None, token=None, check=False):
    payload_root = Path(payload_dir)
    manifest = json.loads((payload_root / "sync-request.json").read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or manifest.get("schemaVersion") != 1 or manifest.get("repository") != REPOSITORY:
        raise ValueError("Invalid mirror sync payload manifest")
    branches = manifest.get("branches") or {}
    source_commit = branches.get(branch)
    if branch == "hub-stable" and not source_commit:
        print("GitHub hub-stable has not been initialized; stable Hub discovery is pending.")
        return
    if not source_commit:
        raise ValueError(f"Mirror sync payload missing commit SHA for branch {branch}")
    branch_dir = payload_root / "branches" / branch
    if not branch_dir.is_dir():
        raise ValueError(f"Mirror sync payload missing directory for branch {branch}")

    parent = fetch(repo, GITEE + ".git", branch) if head(repo, GITEE + ".git", branch) else None
    parent_tree = git(repo, "rev-parse", f"{parent}^{{tree}}").decode().strip() if parent else None
    staged_commit = tree_from_directory(repo, branch_dir)
    if source_releases is None:
        source_releases = {r["tag_name"]: r for r in manifest.get("releases", []) if r.get("tag_name")}
    tree = _build_branch_tree(
        repo, branch, staged_commit, parent_tree=parent_tree,
        verified_inventory=verified_inventory, source_releases=source_releases, token=token,
    )
    _commit_and_push_branch(repo, branch, tree, parent, parent_tree, source_commit, check=check)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--branch", choices=("main", "catalog", "hub-stable", "all"), default="all")
    selection.add_argument("--initialize-main", action="store_true", help="Create main if needed for the first Gitee release")
    parser.add_argument("--from-payload", help="Sync Gitee branches from a prepared sync-payload directory")
    parser.add_argument("--check", action="store_true", help="Verify the intended mirror content without pushing")
    options = parser.parse_args()
    token = resolve_gitee_token() if not options.check else None
    with tempfile.TemporaryDirectory() as directory:
        repo = Path(directory)
        git(repo, "init", "--bare", "--quiet")
        if options.initialize_main:
            if not head(repo, GITEE + ".git", "main"):
                if options.from_payload:
                    sync_from_payload(repo, "main", options.from_payload, token=token, check=options.check)
                else:
                    sync(repo, "main", check=options.check, token=token)
            return
        for branch in (("catalog", "hub-stable", "main") if options.branch == "all" else (options.branch,)):
            if options.from_payload:
                sync_from_payload(repo, branch, options.from_payload, token=token, check=options.check)
            else:
                sync(repo, branch, check=options.check, token=token)


if __name__ == "__main__":
    main()

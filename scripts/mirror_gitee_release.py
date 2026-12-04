"""Copy public GitHub Release attachments to the project's Gitee download mirror."""

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4


PROJECT = "zhao0349/xiaomi-nas-plugin-hub"
GITHUB = f"https://api.github.com/repos/{PROJECT}"
GITEE = f"https://gitee.com/api/v5/repos/{PROJECT}"
MIRROR = f"https://gitee.com/{PROJECT}"
CHUNK = 1024 * 1024
HEADERS = {"User-Agent": "xmhub-release-mirror", "Accept": "application/json"}


class MirrorError(RuntimeError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class PublicRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        dest = urlsplit(newurl)
        if dest.scheme != "https" or dest.username is not None or dest.password is not None:
            raise MirrorError("Invalid redirect from a public download.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


# A Gitee token is only sent in a form to the fixed Gitee API, never on a redirect.
API = build_opener(NoRedirect())
PUBLIC = build_opener(PublicRedirect())


def read_json(url, *, method="GET", data=None, headers=None, missing_ok=False):
    request_headers = {**HEADERS, **(headers or {})}
    if method == "GET" and url.startswith(GITHUB + "/"):
        token = os.getenv("GH_TOKEN")
        if token:
            request_headers["Authorization"] = "Bearer " + token
    request = Request(url, method=method, data=data, headers=request_headers)
    try:
        with API.open(request, timeout=180) as response:
            return json.load(response)
    except HTTPError as exc:
        exc.close()
        if missing_ok and exc.code == 404:
            return None
        raise MirrorError(f"{method} {url}: HTTP {exc.code}") from None
    except (URLError, OSError, ValueError) as exc:
        # Do not print request bodies, redirected URLs or upstream error pages.
        raise MirrorError(f"{method} {url}: {type(exc).__name__}") from None


def pages(url):
    page = 1
    while True:
        rows = read_json(f"{url}?page={page}&per_page=100")
        if not isinstance(rows, list):
            raise MirrorError(f"Invalid listing at {url}")
        yield from rows
        if len(rows) < 100:
            return
        page += 1


def path_component(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]*", value):
        raise MirrorError(f"Unsupported release tag or attachment name: {value!r}")
    return quote(value, safe="+")


def github_release(tag):
    release = read_json(f"{GITHUB}/releases/tags/{path_component(tag)}")
    if release.get("tag_name") != tag or release.get("draft"):
        raise MirrorError(f"{tag} is not a published GitHub release.")
    return release


def github_assets(release):
    rows = release["assets"]
    if len(rows) >= 30:
        rows = pages(f'{GITHUB}/releases/{int(release["id"])}/assets')
    assets = {}
    for asset in rows:
        name = asset["name"]
        path_component(name)
        if (name in assets or asset["state"] != "uploaded" or not isinstance(asset.get("size"), int)
                or asset["size"] < 0 or not re.fullmatch(r"sha256:[0-9a-f]{64}", asset.get("digest") or "")):
            raise MirrorError(f'{release["tag_name"]}/{name}: missing or invalid GitHub upload metadata.')
        assets[name] = asset
    return assets


def gitee_release(tag):
    release = read_json(f"{GITEE}/releases/tags/{path_component(tag)}", missing_ok=True)
    if release is not None and release.get("tag_name") != tag:
        raise MirrorError(f"{tag}: Gitee returned a different release.")
    return release


def gitee_attachments(release_id):
    result = {}
    for entry in pages(f"{GITEE}/releases/{int(release_id)}/attach_files"):
        name = entry["name"]
        if name in result:
            raise MirrorError(f"Duplicate Gitee attachment: {name}")
        result[name] = entry
    return result


def receipt(tag, release_id, source, remote):
    """Cache a completed anonymous verification for immutable Gitee attachment IDs."""
    files = []
    for name, src in sorted(source.items()):
        dst = remote.get(name)
        if not dst or dst["size"] != src["size"]:
            return None
        files.append((name, src["size"], src["digest"], int(dst["id"])))
    data = json.dumps([tag, release_id, files], separators=(",", ":")).encode()
    return f'<!-- xmhub-mirror-v1 {hashlib.sha256(data).hexdigest()} -->'


def verified_gitee_assets(tag):
    """Return sizes from the last completed verification if both public inventories still match."""
    src = github_assets(github_release(tag))
    release = gitee_release(tag)
    if release:
        dst = gitee_attachments(release["id"])
        stamp = receipt(tag, release["id"], src, dst)
        if stamp and (release.get("body") or "").rstrip().endswith(stamp):
            return {name: asset["size"] for name, asset in src.items()}
    raise MirrorError(f"{tag}: release attachments have no current mirror verification.")


def check_public(url, asset, output=None):
    digest = hashlib.sha256()
    size = 0
    try:
        with PUBLIC.open(Request(url, headers={"User-Agent": HEADERS["User-Agent"]}), timeout=180) as response:
            while block := response.read(CHUNK):
                size += len(block)
                if size > asset["size"]:
                    break
                digest.update(block)
                if output is not None:
                    output.write(block)
    except (HTTPError, URLError, OSError) as exc:
        status = f"HTTP {exc.code}" if isinstance(exc, HTTPError) else type(exc).__name__
        if isinstance(exc, HTTPError):
            exc.close()
        raise MirrorError(f"Public download failed: {url} ({status})") from None
    if size != asset["size"] or "sha256:" + digest.hexdigest() != asset["digest"]:
        raise MirrorError(f"{url}: content differs from the GitHub size or SHA-256.")


def upload(endpoint, path, token):
    boundary = "xmhub-" + uuid4().hex
    head = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="access_token"\r\n\r\n{token}\r\n'
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{path.name}"\r\n'
        "Content-Type: application/octet-stream\r\n\r\n"
    ).encode()
    tail = f"\r\n--{boundary}--\r\n".encode()

    def parts(file):
        yield head
        while block := file.read(CHUNK):
            yield block
        yield tail

    with path.open("rb") as file:
        return read_json(endpoint, method="POST", data=parts(file), headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Content-Length": str(len(head) + path.stat().st_size + len(tail)),
        })


def release_form(source, body, token, *, release_id=None):
    fields = {
        "tag_name": source["tag_name"], "name": source["name"] or source["tag_name"],
        "body": body, "prerelease": str(source["prerelease"]).lower(), "access_token": token,
    }
    url = f"{GITEE}/releases"
    if release_id is None:
        fields["target_commitish"] = "main"
    else:
        url += f"/{int(release_id)}"
    return read_json(url, method="POST" if release_id is None else "PATCH", data=urlencode(fields).encode(),
                     headers={"Content-Type": "application/x-www-form-urlencoded"})


def sync_release(source, *, token=None):
    tag = source["tag_name"]
    path_component(tag)
    assets = github_assets(source)
    body = (source["body"] or f"GitHub release: https://github.com/{PROJECT}/releases/tag/{tag}").rstrip()
    title = source["name"] or tag
    release = gitee_release(tag)
    if release is None:
        if token is None:
            raise MirrorError(f"{tag}: release is missing from Gitee.")
        release = release_form(source, body, token)
        if release.get("tag_name") != tag:
            raise MirrorError(f"{tag}: unexpected release creation response.")
    rid = int(release["id"])
    remote = gitee_attachments(rid)
    stamp = receipt(tag, rid, assets, remote)
    recorded_body = (release.get("body") or "").replace("\r\n", "\n").rstrip()
    already_verified = bool(stamp and recorded_body.endswith(stamp))
    if token is None or not already_verified:
        for name, asset in assets.items():
            dest = remote.get(name)
            path = f"/releases/download/{tag}/{name}"
            if dest is None:
                if token is None:
                    raise MirrorError(f"{tag}/{name}: attachment missing from Gitee.")
                source_url = f"https://github.com/{PROJECT}{path}"
                if asset["browser_download_url"] != source_url:
                    raise MirrorError(f"{tag}/{name}: unexpected GitHub asset URL.")
                with tempfile.TemporaryDirectory() as tmp:
                    local = Path(tmp) / name
                    with local.open("wb") as file:
                        check_public(source_url, asset, file)
                    dest = upload(f"{GITEE}/releases/{rid}/attach_files", local, token)
                remote[name] = dest
            if dest.get("name") != name or dest.get("size") != asset["size"]:
                raise MirrorError(f"{tag}/{name}: Gitee name or size differs; refusing to overwrite it.")
            if dest.get("browser_download_url") != MIRROR + path:
                raise MirrorError(f"{tag}/{name}: Gitee did not preserve the public download path.")
            check_public(MIRROR + path, asset)
            print(f"{tag}/{name}: verified anonymous SHA-256", flush=True)
        stamp = receipt(tag, rid, assets, remote)
    desired = f"{body}\n\n{stamp}"
    if token is not None and (desired.replace("\r\n", "\n") != recorded_body or release["name"] != title
                              or release["prerelease"] != source["prerelease"]):
        release_form(source, desired, token, release_id=rid)
    print(f"{tag}: {'unchanged verified attachments' if already_verified and token else 'verified'}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument("--tag", help="sync a single published GitHub release")
    scope.add_argument("--all", action="store_true", help="sync the existing public releases, oldest first")
    parser.add_argument("--verify-only", action="store_true", help="anonymously rehash every selected Gitee attachment; read only")
    args = parser.parse_args()
    token = None
    if not args.verify_only:
        token = os.getenv("GITEE_TOKEN")
        if not token or not token.isascii() or any(c.isspace() for c in token):
            raise MirrorError("Set GITEE_TOKEN to a Gitee API token for this mirror.")
    if args.tag:
        releases = [github_release(args.tag)]
    else:
        releases = [r for r in pages(f"{GITHUB}/releases") if not r["draft"]]
        releases.sort(key=lambda r: r["published_at"])
    for release in releases:
        sync_release(release, token=token)


if __name__ == "__main__":
    try:
        main()
    except (MirrorError, OSError) as exc:
        sys.exit(str(exc))

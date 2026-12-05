"""Copy public GitHub Release attachments to the project's Gitee download mirror."""

from concurrent.futures import ThreadPoolExecutor, as_completed
import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
import threading
import time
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
RANGE_THRESHOLD = 4 * 1024 * 1024
RANGE_CHUNK = 2 * 1024 * 1024
RANGE_WORKERS = 4
TRANSIENT_HTTP_CODES = frozenset({429, 502, 503, 504})
HEADERS = {"User-Agent": "xmhub-release-mirror", "Accept": "application/json"}
CONTENT_RANGE_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+|\*)$")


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


# A Gitee token is only sent in a form or explicit Gitee API header, never on redirects.
API = build_opener(NoRedirect())
PUBLIC = build_opener(PublicRedirect())


def resolve_gitee_token(token=None):
    """Resolve Gitee API token from explicit argument, GITEE_TOKEN, or XMHUB_MIRROR_TOKEN."""
    resolved = token if token is not None else (os.getenv("GITEE_TOKEN") or os.getenv("XMHUB_MIRROR_TOKEN"))
    if not resolved:
        return None
    if not isinstance(resolved, str) or not resolved.isascii() or any(c.isspace() for c in resolved):
        raise MirrorError("Set GITEE_TOKEN or XMHUB_MIRROR_TOKEN to a Gitee API token for this mirror.")
    return resolved


def read_json(url, *, method="GET", data=None, headers=None, missing_ok=False,
              gitee_token=None, retries=3, timeout=180):
    request_headers = {**HEADERS, **(headers or {})}
    if method == "GET" and url.startswith(GITHUB + "/"):
        token = os.getenv("GH_TOKEN")
        if token:
            request_headers["Authorization"] = "Bearer " + token
    elif method == "GET" and url.startswith(GITEE + "/") and gitee_token:
        request_headers["Authorization"] = "Bearer " + gitee_token

    max_attempts = retries if method == "GET" else 1
    for attempt in range(1, max_attempts + 1):
        request = Request(url, method=method, data=data, headers=request_headers)
        try:
            with API.open(request, timeout=timeout) as response:
                return json.load(response)
        except HTTPError as exc:
            code = exc.code
            exc.close()
            if missing_ok and code == 404:
                return None
            if attempt < max_attempts and code in TRANSIENT_HTTP_CODES:
                time.sleep(min(2 * attempt, 6))
                continue
            raise MirrorError(f"{method} {url}: HTTP {code}") from None
        except (URLError, OSError, ValueError) as exc:
            if attempt < max_attempts and not isinstance(exc, json.JSONDecodeError):
                time.sleep(min(2 * attempt, 6))
                continue
            # Do not print request bodies, redirected URLs or upstream error pages.
            raise MirrorError(f"{method} {url}: {type(exc).__name__}") from None


def pages(url, *, gitee_token=None):
    page = 1
    while True:
        rows = read_json(f"{url}?page={page}&per_page=100", gitee_token=gitee_token)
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
    if len(rows) >= 30 and not release.get("_prefetched_assets"):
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


def gitee_release(tag, *, token=None):
    release = read_json(f"{GITEE}/releases/tags/{path_component(tag)}", missing_ok=True, gitee_token=token)
    if release is not None and release.get("tag_name") != tag:
        raise MirrorError(f"{tag}: Gitee returned a different release.")
    return release


def gitee_releases_by_tag(*, token=None):
    releases = {}
    for entry in pages(f"{GITEE}/releases", gitee_token=token):
        tag = entry.get("tag_name")
        if tag and tag not in releases:
            releases[tag] = entry
    return releases


def gitee_attachments(release_id, *, token=None):
    result = {}
    for entry in pages(f"{GITEE}/releases/{int(release_id)}/attach_files", gitee_token=token):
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


_UNSET = object()


def verified_gitee_assets(tag, *, token=None, source_release=None, prefetched_release=_UNSET):
    """Return sizes from the last completed verification if both public inventories still match."""
    src = github_assets(source_release if source_release is not None else github_release(tag))
    release = gitee_release(tag, token=token) if prefetched_release is _UNSET else prefetched_release
    if release:
        dst = gitee_attachments(release["id"], token=token)
        stamp = receipt(tag, release["id"], src, dst)
        if stamp and (release.get("body") or "").rstrip().endswith(stamp):
            return {name: asset["size"] for name, asset in src.items()}
    raise MirrorError(f"{tag}: release attachments have no current mirror verification.")


def _sha256_file(path):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while block := handle.read(CHUNK):
            digest.update(block)
    return "sha256:" + digest.hexdigest()


def _log_transfer(kind, name, done, total, started, last_log, *, force=False):
    now = time.monotonic()
    if total < 1024 * 1024:
        return last_log
    if not force and now - last_log < 15:
        return last_log
    elapsed = max(now - started, 0.001)
    rate = done / (1024 * 1024) / elapsed
    print(
        f"[{kind}] {name}: {done / (1024 * 1024):.2f}/{total / (1024 * 1024):.2f} MiB ({rate:.2f} MiB/s)",
        flush=True,
    )
    return now


def check_public(url, asset, output=None):
    total = asset["size"]
    max_attempts = 3 if (output is None or output.seekable()) else 1
    for attempt in range(1, max_attempts + 1):
        digest = hashlib.sha256()
        size = 0
        started = time.monotonic()
        last_log = started
        if output is not None and attempt > 1:
            output.seek(0)
            output.truncate(0)
        try:
            with PUBLIC.open(Request(url, headers={"User-Agent": HEADERS["User-Agent"]}), timeout=180) as response:
                while block := response.read(CHUNK):
                    size += len(block)
                    if size > total:
                        break
                    digest.update(block)
                    if output is not None:
                        output.write(block)
                    last_log = _log_transfer("verify", asset["name"], size, total, started, last_log)
        except (HTTPError, URLError, OSError) as exc:
            if isinstance(exc, HTTPError):
                code = exc.code
                exc.close()
                if attempt < max_attempts and code in TRANSIENT_HTTP_CODES:
                    time.sleep(min(2 * attempt, 6))
                    continue
                status = f"HTTP {code}"
            else:
                if attempt < max_attempts:
                    time.sleep(min(2 * attempt, 6))
                    continue
                status = type(exc).__name__
            raise MirrorError(f"Public download failed: {url} ({status})") from None
        if size != total or "sha256:" + digest.hexdigest() != asset["digest"]:
            raise MirrorError(f"{url}: content differs from the GitHub size or SHA-256.")
        _log_transfer("verify", asset["name"], size, total, started, last_log, force=True)
        return


def configured_github_mirrors(raw=None):
    if raw is None:
        source = os.getenv("XMHUB_GITHUB_MIRRORS", "")
        items = re.split(r"[\s,]+", source.strip())
    elif isinstance(raw, (list, tuple)):
        items = [str(item).strip() for item in raw]
    else:
        items = re.split(r"[\s,]+", str(raw).strip())
    mirrors = []
    for item in items:
        if not item:
            continue
        parsed = urlsplit(item)
        if (parsed.scheme != "https" or not parsed.netloc
                or parsed.username is not None or parsed.password is not None
                or parsed.query or parsed.fragment):
            raise MirrorError(f"Unsupported GitHub mirror prefix: {item!r}")
        mirrors.append(item.rstrip("/"))
    return mirrors


def _parse_content_range(header_value, expected_total):
    if not header_value:
        return None
    match = CONTENT_RANGE_RE.fullmatch(header_value.strip())
    if not match:
        return None
    start, end, total_str = int(match.group(1)), int(match.group(2)), match.group(3)
    if total_str != "*" and int(total_str) != expected_total:
        return None
    return start, end


def _fetch_range_chunk(url, start, end, expected_total):
    expected_len = end - start + 1
    for attempt in range(1, 4):
        req = Request(url, headers={
            "User-Agent": HEADERS["User-Agent"],
            "Range": f"bytes={start}-{end}",
        })
        try:
            with PUBLIC.open(req, timeout=180) as response:
                status = getattr(response, "status", 200)
                if status != 206:
                    raise MirrorError(f"{url}: expected HTTP 206 for Range request, got {status}")
                parsed = _parse_content_range(response.headers.get("Content-Range"), expected_total)
                if parsed != (start, end):
                    raise MirrorError(f"{url}: unexpected Content-Range {response.headers.get('Content-Range')!r}")
                buf = bytearray()
                while len(buf) < expected_len:
                    part = response.read(min(CHUNK, expected_len - len(buf)))
                    if not part:
                        break
                    buf.extend(part)
                extra = response.read(1)
                if extra or len(buf) != expected_len:
                    raise OSError("Incomplete range chunk")
                return bytes(buf)
        except (HTTPError, URLError, OSError) as exc:
            if isinstance(exc, HTTPError):
                code = exc.code
                exc.close()
                if attempt < 3 and code in TRANSIENT_HTTP_CODES:
                    time.sleep(min(2 * attempt, 4))
                    continue
                raise MirrorError(f"Public download failed: {url} (HTTP {code})") from None
            if attempt < 3:
                time.sleep(min(2 * attempt, 4))
                continue
            raise MirrorError(f"Public download failed: {url} ({type(exc).__name__})") from None


def _download_single_resumable(url, asset, local, initial_response=None):
    total = asset["size"]
    offset = 0
    started = time.monotonic()
    last_log = started
    with local.open("wb") as handle:
        for attempt in range(1, 5):
            try:
                if initial_response is not None and attempt == 1:
                    response_cm = initial_response
                else:
                    headers = {"User-Agent": HEADERS["User-Agent"]}
                    if offset > 0:
                        headers["Range"] = f"bytes={offset}-"
                    response_cm = PUBLIC.open(Request(url, headers=headers), timeout=180)
                with response_cm as response:
                    status = getattr(response, "status", 200)
                    if offset > 0:
                        if status == 200:
                            handle.seek(0)
                            handle.truncate(0)
                            offset = 0
                        elif status == 206:
                            parsed = _parse_content_range(response.headers.get("Content-Range"), total)
                            if parsed is None or parsed[0] != offset:
                                raise MirrorError(f"{url}: invalid resumed Content-Range")
                        else:
                            raise MirrorError(f"{url}: unexpected resume HTTP {status}")
                    while block := response.read(CHUNK):
                        if offset + len(block) > total:
                            raise MirrorError(f"{url}: content exceeds expected GitHub size.")
                        handle.write(block)
                        offset += len(block)
                        last_log = _log_transfer("download", asset["name"], offset, total, started, last_log)
                if offset == total:
                    _log_transfer("download", asset["name"], offset, total, started, last_log, force=True)
                    return
                raise OSError("Truncated response body")
            except (HTTPError, URLError, OSError) as exc:
                if isinstance(exc, HTTPError):
                    code = exc.code
                    exc.close()
                    if attempt < 4 and code in TRANSIENT_HTTP_CODES:
                        time.sleep(min(2 * attempt, 6))
                        continue
                    raise MirrorError(f"Public download failed: {url} (HTTP {code})") from None
                if attempt < 4:
                    time.sleep(min(2 * attempt, 6))
                    continue
                raise MirrorError(f"Public download failed: {url} ({type(exc).__name__})") from None


def _open_range_probe(url):
    probe_req = Request(url, headers={"User-Agent": HEADERS["User-Agent"], "Range": "bytes=0-0"})
    for attempt in range(1, 4):
        try:
            return PUBLIC.open(probe_req, timeout=180)
        except HTTPError as exc:
            code = exc.code
            exc.close()
            if attempt < 3 and code in TRANSIENT_HTTP_CODES:
                time.sleep(min(2 * attempt, 6))
                continue
            raise MirrorError(f"Public download failed: {url} (HTTP {code})") from None
        except (URLError, OSError) as exc:
            if attempt < 3:
                time.sleep(min(2 * attempt, 6))
                continue
            raise MirrorError(f"Public download failed: {url} ({type(exc).__name__})") from None


def _download_candidate(url, asset, local, *, range_threshold=None,
                        chunk_size=None, workers=None):
    range_threshold = RANGE_THRESHOLD if range_threshold is None else range_threshold
    chunk_size = RANGE_CHUNK if chunk_size is None else chunk_size
    workers = RANGE_WORKERS if workers is None else workers
    total = asset["size"]
    if total >= range_threshold and total > 0:
        response = _open_range_probe(url)
        status = getattr(response, "status", 200)
        parsed = _parse_content_range(response.headers.get("Content-Range"), total) if status == 206 else None
        if status == 206 and parsed is not None:
            response.close()
            ranges = [(start, min(start + chunk_size - 1, total - 1)) for start in range(0, total, chunk_size)]
            started = time.monotonic()
            last_log = started
            done = 0
            lock = threading.Lock()
            try:
                with local.open("wb") as handle:
                    handle.truncate(total)
                    with ThreadPoolExecutor(max_workers=min(workers, len(ranges))) as pool:
                        futures = {
                            pool.submit(_fetch_range_chunk, url, start, end, total): (start, end)
                            for start, end in ranges
                        }
                        for future in as_completed(futures):
                            start, end = futures[future]
                            data = future.result()
                            with lock:
                                handle.seek(start)
                                handle.write(data)
                                done += len(data)
                                last_log = _log_transfer("download", asset["name"], done, total, started, last_log)
                _log_transfer("download", asset["name"], done, total, started, last_log, force=True)
            except MirrorError:
                if local.exists():
                    local.unlink()
                _download_single_resumable(url, asset, local)
        else:
            _download_single_resumable(url, asset, local, initial_response=response)
    else:
        _download_single_resumable(url, asset, local)

    if local.stat().st_size != total or _sha256_file(local) != asset["digest"]:
        raise MirrorError(f"{url}: content differs from the GitHub size or SHA-256.")


def download_source_asset(source_url, asset, local, *, range_threshold=None,
                          chunk_size=None, workers=None, extra_mirrors=None):
    effective_threshold = RANGE_THRESHOLD if range_threshold is None else range_threshold
    mirrors = configured_github_mirrors(extra_mirrors) if extra_mirrors is not None else configured_github_mirrors()
    if asset["size"] < 64 * 1024 and effective_threshold == RANGE_THRESHOLD and not mirrors:
        with local.open("wb") as file:
            check_public(source_url, asset, file)
        return

    candidates = [source_url, *(f"{prefix}/{source_url}" for prefix in mirrors)]
    last_error = None
    for index, candidate in enumerate(candidates):
        try:
            _download_candidate(
                candidate, asset, local,
                range_threshold=effective_threshold, chunk_size=chunk_size, workers=workers,
            )
            return
        except MirrorError as exc:
            last_error = exc
            if local.exists():
                local.unlink()
            if index + 1 < len(candidates):
                print(f"{asset['name']}: source attempt {index + 1} failed ({exc}); trying fallback mirror",
                      file=sys.stderr, flush=True)
    raise last_error


def upload(endpoint, path, token):
    boundary = "xmhub-" + uuid4().hex
    head = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="access_token"\r\n\r\n{token}\r\n'
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{path.name}"\r\n'
        "Content-Type: application/octet-stream\r\n\r\n"
    ).encode()
    tail = f"\r\n--{boundary}--\r\n".encode()
    total_size = path.stat().st_size

    def parts(file):
        sent = 0
        started = time.monotonic()
        last_log = started
        yield head
        while block := file.read(CHUNK):
            sent += len(block)
            yield block
            now = time.monotonic()
            if total_size >= 1024 * 1024 and (sent == total_size or now - last_log >= 15):
                elapsed = max(now - started, 0.001)
                rate = sent / (1024 * 1024) / elapsed
                print(
                    f"[upload] {path.name}: {sent / (1024 * 1024):.2f}/{total_size / (1024 * 1024):.2f} MiB ({rate:.2f} MiB/s)",
                    flush=True,
                )
                last_log = now
        yield tail

    with path.open("rb") as file:
        return read_json(endpoint, method="POST", data=parts(file), timeout=300, headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Content-Length": str(len(head) + total_size + len(tail)),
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


def sync_release(source, *, token=None, prefetched_release=_UNSET, return_verified=False):
    tag = source["tag_name"]
    path_component(tag)
    assets = github_assets(source)
    body = (source["body"] or f"GitHub release: https://github.com/{PROJECT}/releases/tag/{tag}").rstrip()
    title = source["name"] or tag
    release = gitee_release(tag, token=token) if prefetched_release is _UNSET else prefetched_release
    if release is None:
        if token is None:
            raise MirrorError(f"{tag}: release is missing from Gitee.")
        release = release_form(source, body, token)
        if release.get("tag_name") != tag:
            raise MirrorError(f"{tag}: unexpected release creation response.")
    rid = int(release["id"])
    remote = gitee_attachments(rid, token=token)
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
                    download_source_asset(source_url, asset, local)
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
    if return_verified:
        return {name: asset["size"] for name, asset in assets.items()}


def sync_releases(releases, *, token=None):
    existing = gitee_releases_by_tag(token=token) if len(releases) > 1 else {}
    verified = {}
    for release in releases:
        tag = release["tag_name"]
        prefetched = existing.get(tag) if len(releases) > 1 else _UNSET
        verified[tag] = sync_release(
            release, token=token, prefetched_release=prefetched, return_verified=True
        )
    return verified


def load_sync_manifest(manifest_path):
    manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or manifest.get("schemaVersion") != 1 or manifest.get("repository") != PROJECT:
        raise MirrorError("Invalid Gitee mirror sync manifest.")
    releases = manifest.get("releases")
    if not isinstance(releases, list):
        raise MirrorError("Invalid Gitee mirror sync manifest releases list.")
    return manifest


def sync_from_manifest(manifest_path, *, token=None, verify_only=False):
    manifest = load_sync_manifest(manifest_path)
    effective_token = None if verify_only else token
    return sync_releases(manifest["releases"], token=effective_token)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument("--tag", help="sync a single published GitHub release")
    scope.add_argument("--all", action="store_true", help="sync the existing public releases, oldest first")
    scope.add_argument("--manifest", help="sync releases from a prepared sync-request.json manifest")
    parser.add_argument("--verify-only", action="store_true", help="anonymously rehash every selected Gitee attachment; read only")
    args = parser.parse_args()
    token = None
    if not args.verify_only:
        token = resolve_gitee_token()
        if not token:
            raise MirrorError("Set GITEE_TOKEN or XMHUB_MIRROR_TOKEN to a Gitee API token for this mirror.")
    if args.manifest:
        sync_from_manifest(args.manifest, token=token, verify_only=args.verify_only)
        return
    if args.tag:
        releases = [github_release(args.tag)]
    else:
        releases = [r for r in pages(f"{GITHUB}/releases") if not r["draft"]]
        releases.sort(key=lambda r: r["published_at"])
    sync_releases(releases, token=token)


if __name__ == "__main__":
    try:
        main()
    except (MirrorError, OSError) as exc:
        sys.exit(str(exc))

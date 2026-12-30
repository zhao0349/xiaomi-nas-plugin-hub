#!/usr/bin/env python3
"""Pull verified GitHub releases/branches inside CNB and push assets over Tencent Cloud intranet.

This script is intentionally self-contained (Python 3.10+ stdlib, git, openssl only)
so it runs directly inside the minimal CNB mirror repository without importing hub/.
"""

from __future__ import annotations

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
import contextlib
import gzip
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import zipfile
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

ROOT = Path(__file__).resolve().parents[1]
PROJECT = "zhao0349/xiaomi-nas-plugin-hub"
GITHUB = f"https://github.com/{PROJECT}"
GITHUB_API = f"https://api.github.com/repos/{PROJECT}"
CNB_WEB = f"https://cnb.cool/{PROJECT}"
CNB_API_DEFAULT = "https://api.cnb.cool"
OFFICIAL_PUBLIC_KEY_REL = ".github/release-signing.pub"
CNB_MAIN_KEPT_EXACT = frozenset({
    ".cnb.yml",
    OFFICIAL_PUBLIC_KEY_REL,
    "install.sh",
    "scripts/cnb_mirror_sync.py",
})
OFFICIAL_PUBLIC_KEY_SHA256 = "b75e02cedf6244df4b18a9fe4f40fbb5f3c36f19c8b6150b687f47f8f9eb232a"
DEFAULT_GITHUB_MIRRORS = (
    "https://ghfast.top",
    "https://gh-proxy.org",
    "https://hk.gh-proxy.org",
)
MAX_GITHUB_MIRRORS = 3

CHUNK = 1024 * 1024
RANGE_THRESHOLD = 4 * 1024 * 1024
RANGE_CHUNK = 2 * 1024 * 1024
RANGE_WORKERS = 4
MAX_PACKAGE_BYTES = 256 * 1024 * 1024
MAX_ARCHIVE_BYTES = 1024 * 1024 * 1024
HEADERS = {"User-Agent": "Xiaomi-NAS-Plugin-Hub-Mirror"}
TRANSIENT_HTTP_CODES = frozenset({408, 429, 500, 502, 503, 504})
TRANSIENT_GIT_ERRORS = (
    "timed out",
    "timeout",
    "failed to connect",
    "could not resolve",
    "connection reset",
    "early eof",
    "remote end hung up",
    "http 502",
    "http 503",
    "http 504",
    "error: 502",
    "error: 503",
    "error: 504",
    "operation too slow",
    "tls connection",
)

GITHUB_ALLOWED_HOSTS = frozenset({
    "github.com",
    "api.github.com",
    "raw.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "objects.githubusercontent.com",
    "github-releases.githubusercontent.com",
})
HUB_TAG_RE = re.compile(r"^v(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
PLUGIN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{2,39}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
CONTENT_RANGE_RE = re.compile(r"bytes\s+(\d+)-(\d+)/(\d+|\*)")
RECEIPT_RE = re.compile(r"(?:\r?\n)*<!--\s*cnb-mirror-verified:v1\s+([0-9a-f]{24})\s*-->\s*$")
STABLE_FIELDS = frozenset({"schemaVersion", "version", "releaseTag", "assetName", "assetSize", "sha256"})
STABLE_OPTIONAL = frozenset({"autoUpdate", "suppressUpdate"})
_GIT_CONFIG_ENV_SUPPORTED: bool | None = None


class MirrorError(RuntimeError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise MirrorError(f"Refused unexpected HTTP {code} redirect from API endpoint: {req.full_url}")


class PublicRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        host = (target.hostname or "").lower().rstrip(".")
        if (
            target.scheme != "https"
            or not host
            or target.username is not None
            or target.password is not None
            or target.port is not None
            or _is_private_or_invalid_host(host)
        ):
            raise MirrorError(f"Refused redirect to disallowed host: {target.netloc}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


API_OPENER = build_opener(NoRedirect())
PUBLIC_OPENER = build_opener(PublicRedirect())


def _is_private_or_invalid_host(host: str) -> bool:
    if not host or "." not in host or host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        return True
    try:
        ip = ipaddress.ip_address(host)
        return not ip.is_global or ip.is_multicast
    except ValueError:
        return False


def path_component(value: str) -> str:
    if not value or "/" in value or "\\" in value or value in {".", ".."} or any(c.isspace() for c in value):
        raise MirrorError(f"Invalid path component: {value!r}")
    return value


def configured_github_mirrors(raw=None) -> list[str]:
    if raw is None:
        source = os.getenv("XMHUB_GITHUB_MIRRORS", "")
        items = [item for item in re.split(r"[\s,]+", source.strip()) if item]
    elif isinstance(raw, (list, tuple)):
        items = [str(item).strip() for item in raw if str(item).strip()]
    else:
        items = [item for item in re.split(r"[\s,]+", str(raw).strip()) if item]
    if len(items) > MAX_GITHUB_MIRRORS:
        raise MirrorError(f"At most {MAX_GITHUB_MIRRORS} GitHub mirror prefixes are allowed")
    mirrors: list[str] = []
    for item in items:
        parsed = urlsplit(item)
        host = (parsed.hostname or "").lower().rstrip(".")
        if (
            parsed.scheme != "https"
            or not host
            or parsed.netloc.lower() != host
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port is not None
            or parsed.query
            or parsed.fragment
            or _is_private_or_invalid_host(host)
            or host in GITHUB_ALLOWED_HOSTS
            or host == "cnb.cool"
            or host.endswith((".cnb.cool", ".myqcloud.com"))
        ):
            raise MirrorError(f"Unsupported GitHub mirror prefix: {item!r}")
        norm = f"https://{host}{parsed.path.rstrip('/')}"
        if norm not in mirrors:
            mirrors.append(norm)
    return mirrors


def merge_mirror_lists(*lists: list[str] | tuple[str, ...]) -> list[str]:
    merged: list[str] = []
    for group in lists:
        for item in group:
            if item not in merged:
                merged.append(item)
    return merged


def resolve_cnb_token(token: str | None = None) -> str | None:
    resolved = token if token is not None else os.getenv("CNB_TOKEN")
    if not resolved:
        return None
    if not isinstance(resolved, str) or not resolved.isascii() or any(c.isspace() for c in resolved):
        raise MirrorError("CNB_TOKEN must be a valid ASCII token")
    return resolved


def cnb_api_base(api_endpoint: str | None = None) -> str:
    raw = (api_endpoint if api_endpoint is not None else os.getenv("CNB_API_ENDPOINT") or CNB_API_DEFAULT).strip()
    parsed = urlsplit(raw)
    if parsed.scheme not in {"https", "http"} or not parsed.netloc or parsed.username or parsed.password:
        raise MirrorError(f"Invalid CNB API endpoint: {raw!r}")
    if parsed.scheme == "http" and (parsed.hostname or "").lower() not in {"127.0.0.1", "localhost"}:
        raise MirrorError(f"CNB API endpoint must use HTTPS: {raw!r}")
    return raw.rstrip("/")


def cnb_repo_slug(slug: str | None = None) -> str:
    return (slug if slug is not None else os.getenv("CNB_REPO_SLUG") or PROJECT).strip("/")


def cnb_git_remote(remote: str | None = None) -> str:
    return (remote if remote is not None else os.getenv("CNB_GIT_REMOTE") or f"{CNB_WEB}.git").strip()


def git_supports_config_env() -> bool:
    global _GIT_CONFIG_ENV_SUPPORTED
    if _GIT_CONFIG_ENV_SUPPORTED is None:
        proc = subprocess.run(["git", "--version"], capture_output=True, text=True, check=False)
        match = re.search(r"(\d+)\.(\d+)", proc.stdout or "")
        version = (int(match.group(1)), int(match.group(2))) if match else (0, 0)
        _GIT_CONFIG_ENV_SUPPORTED = version >= (2, 31)
    return _GIT_CONFIG_ENV_SUPPORTED


@contextlib.contextmanager
def _legacy_credential_helper(env: dict[str, str], remote_url: str, login: str, token: str):
    parsed = urlsplit(remote_url)
    env["XMHUB_GIT_SCHEME"] = parsed.scheme
    env["XMHUB_GIT_HOST"] = parsed.netloc
    env["XMHUB_GIT_LOGIN"] = login
    env["XMHUB_GIT_TOKEN"] = token
    with tempfile.TemporaryDirectory(prefix="xmhub-cnb-auth-") as tmp:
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


def git(
    repo: Path,
    *args: str,
    data: bytes | None = None,
    push: bool = False,
    cnb_token: str | None = None,
    cnb_remote: str | None = None,
) -> bytes:
    env = os.environ.copy()
    token = env.pop("CNB_TOKEN", None)
    if cnb_token is not None:
        token = cnb_token
    env["GIT_TERMINAL_PROMPT"] = "0"
    options = ["-c", "credential.helper="]
    transport = bool(args) and args[0] in {"ls-remote", "fetch", "push"}
    if transport:
        options += ["-c", "http.lowSpeedLimit=1024", "-c", "http.lowSpeedTime=30"]
    auth_ctx = contextlib.nullcontext()
    remote_url = cnb_remote or cnb_git_remote()
    parsed_remote = urlsplit(remote_url)
    trusted_cnb = (
        parsed_remote.scheme == "https" and parsed_remote.hostname == "cnb.cool"
        and parsed_remote.port in (None, 443) and parsed_remote.username is None
        and parsed_remote.password is None and not parsed_remote.query and not parsed_remote.fragment
    )
    if push and parsed_remote.scheme in {"http", "https"} and not trusted_cnb:
        raise MirrorError("Authenticated CNB pushes require the official HTTPS Git remote")
    if transport and trusted_cnb and (push or token):
        if not token:
            raise MirrorError("Pushing to CNB requires CNB_TOKEN")
        for key in list(env):
            if key.startswith("GIT_TRACE") or key == "GIT_CURL_VERBOSE":
                env.pop(key)
        login = "cnb"
        if git_supports_config_env():
            encoded = base64.b64encode(f"{login}:{token}".encode("utf-8")).decode("ascii")
            env["XMHUB_CNB_GIT_AUTH"] = f"Authorization: Basic {encoded}"
            options += [
                f"--config-env=http.{remote_url}.extraHeader=XMHUB_CNB_GIT_AUTH",
                "-c",
                "http.followRedirects=false",
            ]
        else:
            auth_ctx = _legacy_credential_helper(env, remote_url, login, token)

    with auth_ctx as helper:
        if helper is not None:
            options += ["-c", f"credential.helper={helper}", "-c", "http.followRedirects=false"]
        cmd = ["git", "-C", str(repo), *options, *args]
        if not transport:
            return subprocess.check_output(cmd, input=data, env=env)
        for attempt in range(1, 4):
            try:
                return subprocess.check_output(cmd, input=data, env=env, stderr=subprocess.PIPE, timeout=90)
            except subprocess.TimeoutExpired:
                reason = "timed out"
            except subprocess.CalledProcessError as exc:
                error = exc.stderr.decode("utf-8", errors="replace").lower()
                if not any(term in error for term in TRANSIENT_GIT_ERRORS):
                    raise MirrorError(f"git {args[0]} failed: {exc.stderr.decode('utf-8', errors='replace').strip()}") from exc
                reason = "connection failed"
            if attempt == 3:
                raise MirrorError(f"git {args[0]} {reason} after {attempt} attempts")
            print(f"git {args[0]} {reason}; retrying ({attempt}/3)", file=sys.stderr, flush=True)
            time.sleep(2 * attempt)
    raise AssertionError("unreachable")


def head(repo: Path, remote: str, branch: str, *, cnb_token: str | None = None) -> str | None:
    result = git(repo, "ls-remote", "--refs", remote, f"refs/heads/{branch}", cnb_token=cnb_token, cnb_remote=remote).split()
    return result[0].decode("ascii") if result else None


def fetch_branch(repo: Path, remote: str, branch: str, *, cnb_token: str | None = None) -> str:
    git(repo, "fetch", "--quiet", "--depth=1", "--no-tags", remote, f"refs/heads/{branch}", cnb_token=cnb_token, cnb_remote=remote)
    return git(repo, "rev-parse", "FETCH_HEAD").decode("ascii").strip()


def github_head(repo: Path, branch: str, *, mirrors: list[str] | tuple[str, ...] = ()) -> str | None:
    candidates = [f"{GITHUB}.git", *(f"{m}/{GITHUB}.git" for m in mirrors)]
    last_err: Exception | None = None
    for idx, remote in enumerate(candidates):
        try:
            return head(repo, remote, branch)
        except Exception as exc:
            last_err = exc
            if idx < len(candidates) - 1:
                print(f"GitHub ls-remote via {remote} failed ({exc}); trying next mirror...", file=sys.stderr, flush=True)
    assert last_err is not None
    raise MirrorError(f"Unable to query GitHub branch {branch}: {last_err}")


def fetch_github_branch(repo: Path, branch: str, *, mirrors: list[str] | tuple[str, ...] = ()) -> str:
    candidates = [f"{GITHUB}.git", *(f"{m}/{GITHUB}.git" for m in mirrors)]
    last_err: Exception | None = None
    for idx, remote in enumerate(candidates):
        try:
            return fetch_branch(repo, remote, branch)
        except Exception as exc:
            last_err = exc
            if idx < len(candidates) - 1:
                print(f"GitHub fetch via {remote} failed ({exc}); trying next mirror...", file=sys.stderr, flush=True)
    assert last_err is not None
    raise MirrorError(f"Unable to fetch GitHub branch {branch}: {last_err}")


def read_json(
    url: str,
    *,
    method: str = "GET",
    payload: dict | None = None,
    headers: dict[str, str] | None = None,
    missing_ok: bool = False,
    cnb_token: str | None = None,
    retries: int = 3,
    timeout: float = 60,
):
    req_headers = {**HEADERS, **(headers or {})}
    if url.startswith(GITHUB_API):
        gh_token = os.getenv("GH_TOKEN")
        if gh_token:
            req_headers["Authorization"] = f"Bearer {gh_token}"
    elif cnb_token:
        req_headers["Authorization"] = f"Bearer {cnb_token}"
        req_headers.setdefault("Accept", "application/vnd.cnb.api+json")

    body: bytes | None = None
    if payload is not None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")

    max_attempts = retries if method == "GET" else 1
    for attempt in range(1, max_attempts + 1):
        req = Request(url, data=body, headers=req_headers, method=method)
        try:
            with API_OPENER.open(req, timeout=timeout) as response:
                raw = response.read()
                if not raw:
                    return None
                return json.loads(raw.decode("utf-8"))
        except HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read(1024).decode("utf-8", errors="replace").strip()
            finally:
                exc.close()
            if exc.code == 404 and missing_ok:
                return None
            if attempt < max_attempts and exc.code in TRANSIENT_HTTP_CODES:
                time.sleep(min(2 * attempt, 6))
                continue
            detail = f": {err_body}" if err_body else ""
            raise MirrorError(f"{method} {url}: HTTP {exc.code}{detail}") from None
        except (URLError, OSError, json.JSONDecodeError) as exc:
            if attempt < max_attempts:
                time.sleep(min(2 * attempt, 6))
                continue
            raise MirrorError(f"{method} {url}: {exc}") from None
    raise AssertionError("unreachable")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while block := handle.read(CHUNK):
            digest.update(block)
    return digest.hexdigest()


def verify_pinned_public_key(public_key: Path, expected_sha256: str = OFFICIAL_PUBLIC_KEY_SHA256) -> str:
    if not public_key.is_file():
        raise MirrorError(f"Missing official release public key: {public_key}")
    der = subprocess.check_output(["openssl", "pkey", "-pubin", "-in", str(public_key), "-outform", "DER"])
    actual = hashlib.sha256(der).hexdigest()
    if actual != expected_sha256:
        raise MirrorError(f"Public key SHA-256 mismatch: expected {expected_sha256}, got {actual}")
    return actual


def verify_detached_sig(data_path: Path, sig_path: Path, public_key: Path) -> None:
    proc = subprocess.run(
        ["openssl", "dgst", "-sha256", "-verify", str(public_key), "-signature", str(sig_path), str(data_path)],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise MirrorError(f"Signature verification failed for {data_path.name}: {proc.stderr.strip() or proc.stdout.strip()}")


def github_assets(release: dict) -> dict[str, dict]:
    assets: dict[str, dict] = {}
    for asset in release.get("assets") or []:
        if asset.get("state") and asset.get("state") != "uploaded":
            continue
        name = asset.get("name") or ""
        path_component(name)
        digest = asset.get("digest") or ""
        if not digest.startswith("sha256:") or not SHA256_RE.fullmatch(digest[7:]):
            raise MirrorError(f"{release.get('tag_name')}/{name}: missing SHA-256 digest from GitHub")
        size = asset.get("size")
        if type(size) is not int or size <= 0:
            raise MirrorError(f"{release.get('tag_name')}/{name}: invalid asset size")
        if name in assets:
            raise MirrorError(f"Duplicate GitHub asset {name}")
        assets[name] = asset
    return assets


def github_releases_all() -> list[dict]:
    releases: list[dict] = []
    page = 1
    while True:
        rows = read_json(f"{GITHUB_API}/releases?page={page}&per_page=100")
        if not isinstance(rows, list):
            raise MirrorError("Invalid GitHub releases response")
        for row in rows:
            if not row.get("draft"):
                releases.append(row)
        if len(rows) < 100:
            return releases
        page += 1


def github_release(tag: str) -> dict:
    path_component(tag)
    rel = read_json(f"{GITHUB_API}/releases/tags/{tag}")
    if not isinstance(rel, dict) or rel.get("tag_name") != tag:
        raise MirrorError(f"GitHub release not found for tag {tag}")
    return rel


def decode_sync_manifest_gz(raw_b64: str) -> dict:
    try:
        compressed = base64.b64decode(raw_b64.strip(), validate=True)
        payload = gzip.decompress(compressed)
        doc = json.loads(payload.decode("utf-8"))
    except Exception as exc:
        raise MirrorError(f"Invalid SYNC_MANIFEST_GZ payload: {exc}") from exc
    if not isinstance(doc, dict) or doc.get("schemaVersion") != 1 or doc.get("repository") != PROJECT:
        raise MirrorError("SYNC_MANIFEST_GZ repository or schemaVersion mismatch")
    return doc


def _parse_content_range(header_value: str | None, expected_total: int) -> tuple[int, int] | None:
    if not header_value:
        return None
    match = CONTENT_RANGE_RE.fullmatch(header_value.strip())
    if not match:
        return None
    start, end, total_str = int(match.group(1)), int(match.group(2)), match.group(3)
    if total_str != "*" and int(total_str) != expected_total:
        return None
    return start, end


class _RangeNotSupported(Exception):
    pass


def _fetch_range_chunk(url: str, start: int, end: int, expected_total: int) -> bytes:
    expected_len = end - start + 1
    for attempt in range(1, 4):
        req = Request(url, headers={**HEADERS, "Range": f"bytes={start}-{end}"})
        try:
            with PUBLIC_OPENER.open(req, timeout=180) as response:
                status = getattr(response, "status", 200)
                if status == 200:
                    raise _RangeNotSupported()
                if status != 206:
                    raise MirrorError(f"{url}: expected HTTP 206, got {status}")
                parsed = _parse_content_range(response.headers.get("Content-Range"), expected_total)
                if parsed != (start, end):
                    raise MirrorError(f"{url}: unexpected Content-Range {response.headers.get('Content-Range')!r}")
                buf = bytearray()
                while len(buf) < expected_len:
                    part = response.read(min(CHUNK, expected_len - len(buf)))
                    if not part:
                        break
                    buf.extend(part)
                if response.read(1) or len(buf) != expected_len:
                    raise OSError("Incomplete range chunk")
                return bytes(buf)
        except _RangeNotSupported:
            raise
        except (HTTPError, URLError, OSError) as exc:
            if isinstance(exc, HTTPError):
                code = exc.code
                exc.close()
                if attempt < 3 and code in TRANSIENT_HTTP_CODES:
                    time.sleep(min(2 * attempt, 4))
                    continue
                raise MirrorError(f"Download failed: {url} (HTTP {code})") from None
            if attempt < 3:
                time.sleep(min(2 * attempt, 4))
                continue
            raise MirrorError(f"Download failed: {url} ({type(exc).__name__})") from None
    raise AssertionError("unreachable")


def _download_single_stream(url: str, dest: Path, expected_size: int) -> None:
    req = Request(url, headers=HEADERS)
    with PUBLIC_OPENER.open(req, timeout=180) as response, dest.open("wb") as out:
        written = 0
        while block := response.read(CHUNK):
            written += len(block)
            if written > expected_size:
                raise MirrorError(f"{url}: response exceeds expected {expected_size} bytes")
            out.write(block)


def _download_range_parallel(url: str, dest: Path, expected_size: int) -> None:
    ranges = [(start, min(start + RANGE_CHUNK - 1, expected_size - 1)) for start in range(0, expected_size, RANGE_CHUNK)]
    with dest.open("wb") as handle:
        handle.truncate(expected_size)
    with ThreadPoolExecutor(max_workers=RANGE_WORKERS) as pool:
        future_map = {
            pool.submit(_fetch_range_chunk, url, start, end, expected_size): start
            for start, end in ranges
        }
        with dest.open("r+b") as handle:
            for future in as_completed(future_map):
                start = future_map[future]
                chunk_bytes = future.result()
                handle.seek(start)
                handle.write(chunk_bytes)


def download_source_asset(
    source_url: str,
    asset: dict,
    dest: Path,
    *,
    mirrors: list[str] | tuple[str, ...] = (),
) -> None:
    expected_size = asset["size"]
    expected_digest = asset["digest"]
    candidates = [source_url, *(f"{prefix}/{source_url}" for prefix in mirrors)]
    errors: list[str] = []
    for url in candidates:
        dest.unlink(missing_ok=True)
        try:
            if expected_size >= RANGE_THRESHOLD:
                try:
                    _download_range_parallel(url, dest, expected_size)
                except _RangeNotSupported:
                    dest.unlink(missing_ok=True)
                    _download_single_stream(url, dest, expected_size)
            else:
                _download_single_stream(url, dest, expected_size)
            actual_size = dest.stat().st_size
            actual_digest = "sha256:" + _sha256_file(dest)
            if actual_size != expected_size or actual_digest != expected_digest:
                raise MirrorError(f"{url}: size or SHA-256 mismatch")
            return
        except Exception as exc:
            dest.unlink(missing_ok=True)
            errors.append(f"{url}: {exc}")
    raise MirrorError(f"Failed to download {asset['name']} from GitHub or mirrors: {'; '.join(errors)}")


def cnb_list_releases(api_base: str, slug: str, token: str) -> dict[str, dict]:
    releases: dict[str, dict] = {}
    page = 1
    while True:
        rows = read_json(f"{api_base}/{slug}/-/releases?page={page}&page_size=100", cnb_token=token)
        if not isinstance(rows, list):
            raise MirrorError("Invalid CNB releases listing response")
        for row in rows:
            tag = row.get("tag_name")
            if tag and tag not in releases:
                releases[tag] = row
        if len(rows) < 100:
            return releases
        page += 1


def cnb_release_by_tag(api_base: str, slug: str, tag: str, token: str) -> dict | None:
    rel = read_json(f"{api_base}/{slug}/-/releases/tags/{path_component(tag)}", missing_ok=True, cnb_token=token)
    if rel is not None and rel.get("tag_name") != tag:
        raise MirrorError(f"CNB returned unexpected release tag for {tag}")
    return rel


def cnb_create_release(
    api_base: str,
    slug: str,
    *,
    tag_name: str,
    name: str,
    body: str,
    prerelease: bool,
    make_latest: str,
    token: str,
) -> dict:
    return read_json(
        f"{api_base}/{slug}/-/releases",
        method="POST",
        payload={
            "tag_name": tag_name,
            "name": name or tag_name,
            "body": body,
            "draft": False,
            "prerelease": bool(prerelease),
            "make_latest": make_latest,
            "target_commitish": "main",
        },
        cnb_token=token,
    )


def cnb_patch_release(
    api_base: str,
    slug: str,
    release_id: str,
    *,
    name: str | None = None,
    body: str | None = None,
    prerelease: bool | None = None,
    make_latest: str | None = None,
    token: str,
) -> None:
    payload: dict[str, object] = {}
    if name is not None:
        payload["name"] = name
    if body is not None:
        payload["body"] = body
    if prerelease is not None:
        payload["prerelease"] = bool(prerelease)
    if make_latest is not None:
        payload["make_latest"] = make_latest
    read_json(f"{api_base}/{slug}/-/releases/{release_id}", method="PATCH", payload=payload, cnb_token=token)


def _with_ttl_zero(url: str) -> str:
    parsed = urlsplit(url)
    query_pairs = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True) if k != "ttl"]
    query_pairs.append(("ttl", "0"))
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(query_pairs), parsed.fragment))


def upload_cnb_asset(
    api_base: str,
    slug: str,
    release_id: str,
    local_path: Path,
    asset_name: str,
    expected_size: int,
    token: str,
) -> None:
    upload_meta = read_json(
        f"{api_base}/{slug}/-/releases/{release_id}/asset-upload-url",
        method="POST",
        payload={"asset_name": asset_name, "size": expected_size, "overwrite": True, "ttl": 0},
        cnb_token=token,
    )
    upload_url = (upload_meta or {}).get("upload_url") or ""
    raw_verify_url = (upload_meta or {}).get("verify_url") or ""
    if not upload_url or not raw_verify_url:
        raise MirrorError(f"CNB asset-upload-url missing upload_url or verify_url for {asset_name}")

    api_parsed = urlsplit(api_base)
    allow_local_http = api_parsed.scheme == "http" and (api_parsed.hostname or "").lower() in {"127.0.0.1", "localhost"}
    up_parsed = urlsplit(upload_url)
    if up_parsed.scheme not in ({"https", "http"} if allow_local_http else {"https"}):
        raise MirrorError(f"Refused non-HTTPS CNB upload URL: {upload_url}")

    verify_url = _with_ttl_zero(urljoin(api_base + "/", raw_verify_url))
    ver_parsed = urlsplit(verify_url)
    if ver_parsed.scheme != api_parsed.scheme or ver_parsed.netloc != api_parsed.netloc:
        raise MirrorError(f"CNB verify_url points outside API endpoint: {verify_url}")

    with local_path.open("rb") as stream:
        put_req = Request(
            upload_url,
            data=stream,
            method="PUT",
            headers={
                "Content-Type": "application/octet-stream",
                "Content-Length": str(expected_size),
            },
        )
        try:
            with API_OPENER.open(put_req, timeout=300) as resp:
                if getattr(resp, "status", 200) not in {200, 201, 204}:
                    raise MirrorError(f"CNB upload PUT returned HTTP {resp.status}")
        except HTTPError as exc:
            exc.close()
            raise MirrorError(f"CNB upload PUT failed for {asset_name}: HTTP {exc.code}") from None
        except URLError as exc:
            raise MirrorError(f"CNB upload PUT failed for {asset_name}: {exc}") from None

    read_json(verify_url, method="POST", cnb_token=token, timeout=60)


def cnb_assets_by_name(release: dict | None) -> dict[str, dict]:
    assets: dict[str, dict] = {}
    for entry in (release or {}).get("assets") or []:
        name = entry.get("name")
        if name:
            assets[name] = entry
    return assets


def compute_receipt(source_assets: dict[str, dict], remote_assets: dict[str, dict], bundle_pins: dict[str, str] | None = None) -> str | None:
    parts: list[str] = []
    for name in sorted(source_assets):
        src = source_assets[name]
        dst = remote_assets.get(name)
        if dst is None:
            return None
        if dst.get("name") != name or dst.get("size") != src["size"]:
            return None
        if dst.get("expired_at"):
            return None
        expected_hex = src["digest"][7:].lower()
        if dst.get("hash_algo") == "sha256" and dst.get("hash_value"):
            if str(dst["hash_value"]).lower() != expected_hex:
                return None
        inner = (bundle_pins or {}).get(name)
        parts.append(f"{name}:{dst.get('id', '')}:{src['size']}:{expected_hex}" + (f":bundle:{inner}" if inner else ""))
    digest = hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()[:24]
    return f"<!-- cnb-mirror-verified:v1 {digest} -->"


def _asset_already_verified(src_asset: dict, dst_asset: dict | None, *, body: str, receipt: str | None) -> bool:
    if dst_asset is None:
        return False
    if dst_asset.get("name") != src_asset["name"] or dst_asset.get("size") != src_asset["size"]:
        return False
    if dst_asset.get("expired_at"):
        return False
    expected_hex = src_asset["digest"][7:].lower()
    if dst_asset.get("hash_algo") == "sha256" and dst_asset.get("hash_value"):
        return str(dst_asset["hash_value"]).lower() == expected_hex
    return bool(receipt and body.rstrip().endswith(receipt))


def _latest_stable_hub_tag(releases: list[dict]) -> str | None:
    best: tuple[tuple[int, int, int], str] | None = None
    for rel in releases:
        tag = rel.get("tag_name") or ""
        if rel.get("prerelease") or rel.get("draft"):
            continue
        match = HUB_TAG_RE.fullmatch(tag)
        if not match:
            continue
        ver = (int(match.group(1)), int(match.group(2)), int(match.group(3)))
        if best is None or ver > best[0]:
            best = (ver, tag)
    return best[1] if best is not None else None


def _strip_receipt(body: str) -> str:
    return RECEIPT_RE.sub("", body or "").rstrip()


def _compose_release_body(source_release: dict, receipt: str | None) -> str:
    tag = source_release["tag_name"]
    base_body = _strip_receipt(source_release.get("body") or f"GitHub release: {GITHUB}/releases/tag/{tag}")
    if receipt:
        return f"{base_body}\n\n{receipt}" if base_body else receipt
    return base_body


def verify_package_digest(path: Path, expected: str) -> None:
    with zipfile.ZipFile(path) as envelope:
        if sorted(envelope.namelist()) != ["package.sig", "package.zip"]:
            raise MirrorError(f"Unexpected package envelope: {path.name}")
        member = envelope.getinfo("package.zip")
        if member.file_size > MAX_PACKAGE_BYTES:
            raise MirrorError(f"Package bundle exceeds the size limit: {path.name}")
        with envelope.open(member) as body:
            h = hashlib.sha256()
            for part in iter(lambda: body.read(CHUNK), b""):
                h.update(part)
    if h.hexdigest() != expected:
        raise MirrorError(f"Signed catalog bundle digest mismatch: {path.name}")


def sync_releases(
    releases: list[dict],
    *,
    api_base: str,
    slug: str,
    token: str,
    mirrors: list[str] | tuple[str, ...] = (),
    force: bool = False,
    catalog_pins: dict[tuple[str, str], str] | None = None,
) -> dict[str, dict[str, tuple[int, str]]]:
    existing = cnb_list_releases(api_base, slug, token)
    latest_hub_tag = _latest_stable_hub_tag(releases)
    verified_assets: dict[str, dict[str, tuple[int, str]]] = {}

    for rel in releases:
        tag = rel["tag_name"]
        src_assets = github_assets(rel)
        make_latest = "true" if tag == latest_hub_tag else "false"
        base_body = _strip_receipt(rel.get("body") or f"GitHub release: {GITHUB}/releases/tag/{tag}")
        cnb_rel = existing.get(tag)
        if cnb_rel is None:
            cnb_rel = cnb_create_release(
                api_base,
                slug,
                tag_name=tag,
                name=rel.get("name") or tag,
                body=base_body,
                prerelease=bool(rel.get("prerelease")),
                make_latest=make_latest,
                token=token,
            )
            cnb_rel = cnb_release_by_tag(api_base, slug, tag, token) or cnb_rel

        remote_assets = cnb_assets_by_name(cnb_rel)
        pins = {name: digest for (rel_tag, name), digest in (catalog_pins or {}).items() if rel_tag == tag}
        current_receipt = compute_receipt(src_assets, remote_assets, pins)
        current_body = cnb_rel.get("body") or ""
        missing_or_stale = [
            name for name, src in src_assets.items()
            if force or not _asset_already_verified(src, remote_assets.get(name), body=current_body, receipt=current_receipt)
        ]

        # One-time read on upgrading an old receipt, then reuse the verified binding.
        check_bundles = set(pins) & src_assets.keys() if not (current_receipt and current_body.rstrip().endswith(current_receipt)) else set()
        to_read = set(missing_or_stale) | check_bundles
        if to_read:
            with tempfile.TemporaryDirectory(prefix="xmhub-cnb-assets-") as tmp:
                tmp_dir = Path(tmp)
                for name in sorted(to_read):
                    src = src_assets[name]
                    source_url = src.get("browser_download_url") or f"{GITHUB}/releases/download/{tag}/{name}"
                    local_file = tmp_dir / name
                    print(f"[CNB sync] Fetching {tag}/{name} ({src['size']} bytes)...", flush=True)
                    download_source_asset(source_url, src, local_file, mirrors=mirrors)
                    if name in pins:
                        verify_package_digest(local_file, pins[name])
                    if name in missing_or_stale:
                        print(f"[CNB sync] Uploading {tag}/{name} to CNB release {cnb_rel['id']}...", flush=True)
                        upload_cnb_asset(api_base, slug, str(cnb_rel["id"]), local_file, name, src["size"], token)
                    local_file.unlink(missing_ok=True)
            cnb_rel = cnb_release_by_tag(api_base, slug, tag, token)
            if cnb_rel is None:
                raise MirrorError(f"CNB release disappeared after upload: {tag}")
            remote_assets = cnb_assets_by_name(cnb_rel)

        final_receipt = compute_receipt(src_assets, remote_assets, pins)
        if src_assets and final_receipt is None:
            raise MirrorError(f"CNB release {tag} failed post-upload attachment verification")

        desired_body = _compose_release_body(rel, final_receipt)
        desired_name = rel.get("name") or tag
        desired_pre = bool(rel.get("prerelease"))
        if (
            cnb_rel.get("name") != desired_name
            or (cnb_rel.get("body") or "") != desired_body
            or bool(cnb_rel.get("prerelease")) != desired_pre
            or (tag == latest_hub_tag and not cnb_rel.get("is_latest"))
        ):
            cnb_patch_release(
                api_base,
                slug,
                str(cnb_rel["id"]),
                name=desired_name,
                body=desired_body,
                prerelease=desired_pre,
                make_latest=make_latest,
                token=token,
            )

        verified_assets[tag] = {name: (asset["size"], asset["digest"][7:]) for name, asset in src_assets.items()}

    return verified_assets


def entries(repo: Path, commit: str):
    for line in git(repo, "ls-tree", "-rz", commit).split(b"\0"):
        if line:
            meta, name = line.split(b"\t", 1)
            yield name.decode("utf-8"), meta


def license_file(path: str) -> bool:
    if path in {"LICENSE", "COPYING.md", "NOTICE", "NOTICE.txt", "NOTICE.md"}:
        return True
    if path.startswith(("adapters/", "companion/pcbackup/")) and "/licenses/" in path:
        filename = path.rsplit("/", 1)[1]
        return filename.startswith(("LICENSE", "COPYING", "NOTICE")) or filename.endswith((".txt", ".rst", ".md"))
    return path.startswith(("adapters/", "hub/web/assets/")) and "/assets/" in path and path.endswith(".LICENSE.txt")


def mirror_readme(payload: bytes, stable_tag: str | None = None) -> bytes:
    original = payload.decode("utf-8")
    newline = "\r\n" if "\r\n" in original else "\n"
    title, rest = original.split(newline, 1)
    stable_link = f"[下载 Hub 稳定版 {stable_tag}]({CNB_WEB}/-/releases/tag/{stable_tag})　" if stable_tag else ""
    notice = (
        f"> **此仓库仅作 Release 镜像**　{stable_link}[在 CNB 下载发行附件]({CNB_WEB}/-/releases)。"
        f"[项目源码]({GITHUB})、[问题反馈]({GITHUB}/issues)和[贡献指南]({GITHUB}/blob/main/CONTRIBUTING.md)均在 GitHub。"
    )

    def redirect_link(match):
        url = match[1]
        if url.startswith(("#", "/")) or urlsplit(url).scheme or license_file(urlsplit(url).path):
            return match[0]
        return f"]({GITHUB}/blob/main/{url})"

    return (title + newline * 2 + notice + newline + re.sub(r"\]\(([^\s)]+)\)", redirect_link, rest)).encode("utf-8")


def main_tree(repo: Path, source: str, public_key: Path, *, expected_pub_sha256: str, stable_tag: str | None = None) -> str:
    verify_pinned_public_key(public_key, expected_pub_sha256)
    kept_exact = CNB_MAIN_KEPT_EXACT
    git(repo, "read-tree", "--empty")
    selected = bytearray()
    seen_required: set[str] = set()
    for name, meta in entries(repo, source):
        if name != "README.md" and name not in kept_exact and not license_file(name):
            continue
        if not meta.startswith((b"100644 blob ", b"100755 blob ")):
            raise MirrorError(f"Unexpected mirror file type: {name}")
        blob_sha = meta.split()[2].decode("ascii")
        if name == "README.md":
            readme = mirror_readme(git(repo, "cat-file", "blob", blob_sha), stable_tag)
            meta = b"100644 blob " + git(repo, "hash-object", "-w", "--stdin", data=readme).strip()
        elif name == OFFICIAL_PUBLIC_KEY_REL:
            pub_bytes = git(repo, "cat-file", "blob", blob_sha)
            if pub_bytes != public_key.read_bytes():
                raise MirrorError("Source main public key differs from verified local trust anchor")
            seen_required.add(name)
        elif name in kept_exact:
            seen_required.add(name)
        selected.extend(meta + b"\t" + name.encode("utf-8") + b"\0")
    missing_req = kept_exact - seen_required
    if missing_req:
        raise MirrorError(f"Source main missing required CNB mirror file(s): {sorted(missing_req)}")
    git(repo, "update-index", "-z", "--index-info", data=bytes(selected))
    return git(repo, "write-tree").decode("ascii").strip()


def verify_and_inspect_catalog(
    repo: Path,
    source_commit: str,
    directory: Path,
    public_key: Path,
    *,
    verified_inventory: dict[str, dict[str, tuple[int, str]]] | None = None,
) -> tuple[str, set[str], list[str] | None]:
    for name, meta in entries(repo, source_commit):
        if (
            not meta.startswith(b"100644 blob ")
            or (name not in {"catalog.json", "catalog.json.sig"} and not re.fullmatch(r"icons/[a-z0-9][a-z0-9-]{2,39}\.png", name))
        ):
            raise MirrorError(f"Unexpected catalog file: {name}")
        path = directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(git(repo, "cat-file", "blob", meta.split()[2].decode("ascii")))
    catalog_file = directory / "catalog.json"
    sig_file = directory / "catalog.json.sig"
    if not catalog_file.is_file() or not sig_file.is_file():
        raise MirrorError("Missing catalog.json or catalog.json.sig")
    verify_detached_sig(catalog_file, sig_file, public_key)
    catalog = json.loads(catalog_file.read_text(encoding="utf-8"))
    if not isinstance(catalog, dict) or catalog.get("schemaVersion") != 1 or not isinstance(catalog.get("packages"), list):
        raise MirrorError("Invalid catalog.json schema")

    catalog_mirrors: list[str] | None = None
    if "githubMirrors" in catalog:
        catalog_mirrors = configured_github_mirrors(catalog["githubMirrors"])

    icons: set[Path] = set()
    tags: set[str] = set()
    for pkg in catalog["packages"]:
        pid = str(pkg.get("id", ""))
        if not PLUGIN_ID_RE.fullmatch(pid) or not SHA256_RE.fullmatch(str(pkg.get("sha256", ""))):
            raise MirrorError(f"Invalid catalog package entry: {pid!r}")
        icon = f"icons/{pid}.png"
        if pkg.get("icon") != icon or not SHA256_RE.fullmatch(str(pkg.get("iconSha256", ""))):
            raise MirrorError(f"Invalid catalog icon metadata for {pid}")
        icon_path = directory / icon
        if not icon_path.is_file() or _sha256_file(icon_path) != pkg["iconSha256"]:
            raise MirrorError(f"Catalog icon SHA-256 mismatch for {pid}")
        icons.add(icon_path)
        tag = pkg.get("releaseTag")
        asset = pkg.get("assetName")
        size = pkg.get("assetSize")
        if tag:
            tags.add(tag)
        if verified_inventory is not None and tag and asset:
            if verified_inventory.get(tag, {}).get(asset, (None, None))[0] != size:
                raise MirrorError(f"CNB does not have verified attachment {tag}/{asset}")
    if (directory / "icons").is_dir() and set((directory / "icons").glob("*")) != icons:
        raise MirrorError("Catalog contains undeclared icons")
    return git(repo, "rev-parse", f"{source_commit}^{{tree}}").decode("ascii").strip(), tags, catalog_mirrors


def read_stable_manifest(repo: Path, commit: str, directory: Path, public_key: Path) -> tuple[str, dict]:
    expected = {"hub-release.json", "hub-release.json.sig"}
    files = dict(entries(repo, commit))
    if files.keys() != expected:
        raise MirrorError("hub-stable must contain only hub-release.json and hub-release.json.sig")
    for name, meta in files.items():
        if not meta.startswith(b"100644 blob "):
            raise MirrorError(f"Unexpected hub-stable file type: {name}")
        (directory / name).write_bytes(git(repo, "cat-file", "blob", meta.split()[2].decode("ascii")))
    manifest_file = directory / "hub-release.json"
    verify_detached_sig(manifest_file, directory / "hub-release.json.sig", public_key)
    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    if (
        not isinstance(manifest, dict)
        or not (STABLE_FIELDS <= manifest.keys() <= (STABLE_FIELDS | STABLE_OPTIONAL))
        or manifest["schemaVersion"] != 1
        or manifest["assetName"] != "xmhub-bootstrap.tar.gz"
        or manifest["releaseTag"] != "v" + str(manifest["version"])
        or type(manifest["assetSize"]) is not int
        or not 0 < manifest["assetSize"] <= MAX_ARCHIVE_BYTES
        or not SHA256_RE.fullmatch(str(manifest["sha256"]))
    ):
        raise MirrorError("Invalid signed hub-release.json schema")
    return git(repo, "rev-parse", f"{commit}^{{tree}}").decode("ascii").strip(), manifest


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

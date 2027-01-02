"""Stdlib-only HTTP, SSRF guard, signature verification, and GitHub/CNB release API helpers."""

from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
import gzip
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import contextlib
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

PROJECT = "zhao0349/xiaomi-nas-plugin-hub"
GITHUB = f"https://github.com/{PROJECT}"
GITHUB_API = f"https://api.github.com/repos/{PROJECT}"
CNB_WEB = f"https://cnb.cool/{PROJECT}"
CNB_API_DEFAULT = "https://api.cnb.cool"
OFFICIAL_PUBLIC_KEY_REL = ".github/release-signing.pub"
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


def _resolve_opener(name: str, default):
    for mod_name in ("scripts.cnb_mirror_sync", "cnb_mirror_sync"):
        mod = sys.modules.get(mod_name)
        if mod is not None:
            candidate = getattr(mod, name, None)
            if candidate is not None and candidate is not default:
                return candidate
    return default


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
            with _resolve_opener("API_OPENER", API_OPENER).open(req, timeout=timeout) as response:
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
            with _resolve_opener("PUBLIC_OPENER", PUBLIC_OPENER).open(req, timeout=180) as response:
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
    with _resolve_opener("PUBLIC_OPENER", PUBLIC_OPENER).open(req, timeout=180) as response, dest.open("wb") as out:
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
            with _resolve_opener("API_OPENER", API_OPENER).open(put_req, timeout=300) as resp:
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
        if _resolve_opener("git_supports_config_env", git_supports_config_env)():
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
            return _resolve_opener("head", head)(repo, remote, branch)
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

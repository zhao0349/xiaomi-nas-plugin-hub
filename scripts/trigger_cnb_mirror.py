#!/usr/bin/env python3
"""Trigger a CNB Cloud Native Build mirror sync from GitHub Actions and optionally poll its status."""

from __future__ import annotations

import argparse
import base64
import gzip
import json
import os
from pathlib import Path
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from hub.mirror_transport import (
    CNB_REPOSITORY_URL,
    DEFAULT_GITHUB_MIRROR_PREFIXES,
    PROJECT_SLUG,
    parse_github_mirrors_input,
)

GITHUB_API = f"https://api.github.com/repos/{PROJECT_SLUG}"
CNB_API_DEFAULT = "https://api.cnb.cool"
MAX_MANIFEST_ENV_BYTES = 24576
TRANSIENT_HTTP_CODES = frozenset({408, 429, 500, 502, 503, 504})
SUCCESS_STATUSES = frozenset({"success", "passed"})
FAILURE_STATUSES = frozenset({"error", "failed", "failure", "cancel", "cancelled", "canceled", "timeout"})


class TriggerError(RuntimeError):
    pass


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise TriggerError(f"Refused unexpected HTTP {code} redirect from {req.full_url}")


_OPENER = build_opener(_NoRedirect())


def _resolve_trigger_token(token: str | None = None) -> str | None:
    resolved = token if token is not None else (os.getenv("CNB_TRIGGER_TOKEN") or os.getenv("CNB_TOKEN"))
    if not resolved:
        return None
    if not isinstance(resolved, str) or not resolved.isascii() or any(c.isspace() for c in resolved):
        raise TriggerError("Set CNB_TRIGGER_TOKEN to a valid ASCII CNB access token")
    return resolved


def _api_base(raw: str | None = None) -> str:
    value = (raw if raw is not None else os.getenv("CNB_API_ENDPOINT") or CNB_API_DEFAULT).strip()
    parsed = urlsplit(value)
    if parsed.scheme not in {"https", "http"} or not parsed.netloc or parsed.username or parsed.password:
        raise TriggerError(f"Invalid CNB_API_ENDPOINT: {value!r}")
    if parsed.scheme == "http" and (parsed.hostname or "").lower() not in {"127.0.0.1", "localhost"}:
        raise TriggerError("CNB_API_ENDPOINT must use HTTPS")
    return value.rstrip("/")


def _http_json(
    url: str,
    *,
    method: str = "GET",
    payload: dict | None = None,
    headers: dict[str, str] | None = None,
    retries: int = 3,
    timeout: float = 30,
):
    req_headers = {"User-Agent": "Xiaomi-NAS-Plugin-Hub-Trigger", **(headers or {})}
    if url.startswith(GITHUB_API):
        gh_token = os.getenv("GH_TOKEN")
        if gh_token:
            req_headers["Authorization"] = f"Bearer {gh_token}"
    body: bytes | None = None
    if payload is not None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")

    attempts = retries if method == "GET" else 1
    for attempt in range(1, attempts + 1):
        req = Request(url, data=body, headers=req_headers, method=method)
        try:
            with _OPENER.open(req, timeout=timeout) as resp:
                raw = resp.read()
                return json.loads(raw.decode("utf-8")) if raw else {}
        except HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read(1024).decode("utf-8", errors="replace").strip()
            finally:
                exc.close()
            if attempt < attempts and exc.code in TRANSIENT_HTTP_CODES:
                time.sleep(min(2 * attempt, 6))
                continue
            raise TriggerError(f"{method} {url}: HTTP {exc.code}" + (f" ({err_body})" if err_body else "")) from exc
        except (URLError, OSError, json.JSONDecodeError) as exc:
            if attempt < attempts:
                time.sleep(min(2 * attempt, 6))
                continue
            raise TriggerError(f"{method} {url}: {exc}") from exc
    raise AssertionError("unreachable")


def _compact_release(rel: dict) -> dict:
    assets = []
    for asset in rel.get("assets") or []:
        if asset.get("state") and asset.get("state") != "uploaded":
            continue
        assets.append({
            "name": asset["name"],
            "size": asset["size"],
            "digest": asset.get("digest") or "",
            "browser_download_url": asset.get("browser_download_url") or "",
        })
    return {
        "tag_name": rel["tag_name"],
        "name": rel.get("name") or rel["tag_name"],
        "prerelease": bool(rel.get("prerelease")),
        "published_at": rel.get("published_at") or "",
        "assets": assets,
    }


def collect_compact_manifest(*, tag: str = "", extra_mirrors: list[str] | None = None) -> dict:
    releases: list[dict] = []
    page = 1
    while True:
        rows = _http_json(f"{GITHUB_API}/releases?page={page}&per_page=100")
        if not isinstance(rows, list):
            raise TriggerError("Unexpected GitHub releases listing response")
        for row in rows:
            if not row.get("draft"):
                releases.append(_compact_release(row))
        if len(rows) < 100:
            break
        page += 1
    if tag and not any(rel["tag_name"] == tag for rel in releases):
        single = _http_json(f"{GITHUB_API}/releases/tags/{tag}")
        if not isinstance(single, dict) or single.get("tag_name") != tag:
            raise TriggerError(f"GitHub release tag not found: {tag}")
        releases.append(_compact_release(single))
    releases.sort(key=lambda r: (r.get("published_at") or "", r.get("tag_name") or ""))
    return {
        "schemaVersion": 1,
        "repository": PROJECT_SLUG,
        "targetTag": tag or None,
        "githubMirrors": list(extra_mirrors if extra_mirrors is not None else DEFAULT_GITHUB_MIRROR_PREFIXES),
        "releases": releases,
    }


def encode_compact_manifest_gz(manifest: dict, *, max_bytes: int = MAX_MANIFEST_ENV_BYTES) -> str | None:
    raw = json.dumps(manifest, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    encoded = base64.b64encode(gzip.compress(raw, compresslevel=9)).decode("ascii")
    if len(encoded) > max_bytes:
        return None
    return encoded


def start_cnb_build(
    *,
    api_base: str,
    slug: str,
    token: str,
    event: str = "api_trigger_mirror",
    branch: str = "main",
    title: str,
    env: dict[str, str],
) -> tuple[str, str]:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.cnb.api+json",
    }
    resp = _http_json(
        f"{api_base}/{slug}/-/build/start",
        method="POST",
        payload={
            "event": event,
            "branch": branch,
            "title": title,
            "sync": "false",
            "env": env,
        },
        headers=headers,
        timeout=30,
    )
    if not resp.get("success") and not resp.get("sn"):
        raise TriggerError(f"CNB failed to start build: {resp.get('message') or resp}")
    sn = str(resp.get("sn") or "").strip()
    if not sn:
        raise TriggerError(f"CNB build start response missing sn: {resp}")
    build_url = str(resp.get("buildLogUrl") or f"https://cnb.cool/{slug}/-/build/logs/{sn}")
    return sn, build_url


def poll_cnb_build(
    *,
    api_base: str,
    slug: str,
    sn: str,
    token: str,
    build_url: str,
    poll_interval: float = 10.0,
    wait_timeout: float = 1200.0,
) -> str:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.cnb.api+json",
    }
    deadline = time.monotonic() + max(0.1, wait_timeout)
    transient_status_errors = 0
    while True:
        try:
            data = _http_json(f"{api_base}/{slug}/-/build/status/{sn}", headers=headers, retries=2, timeout=30)
            transient_status_errors = 0
        except TriggerError as exc:
            msg = str(exc)
            if "HTTP 401" in msg or "HTTP 403" in msg:
                raise TriggerError(
                    f"CNB build {sn} was triggered ({build_url}), but polling status failed ({msg}). "
                    "Ensure CNB_TRIGGER_TOKEN has repo-cnb-detail:r or re-run with wait=false."
                ) from exc
            transient_status_errors += 1
            if transient_status_errors >= 5 or time.monotonic() >= deadline:
                raise
            time.sleep(min(poll_interval, max(0.05, deadline - time.monotonic())))
            continue

        status = str(data.get("status") or "").strip().lower()
        if status in SUCCESS_STATUSES:
            print(f"CNB build {sn} completed with status={status}: {build_url}", flush=True)
            return status
        if status in FAILURE_STATUSES:
            raise TriggerError(f"CNB build {sn} ended with status={status}: {build_url}")
        if time.monotonic() >= deadline:
            raise TriggerError(f"Timed out waiting for CNB build {sn} (last status={status or 'unknown'}): {build_url}")
        print(f"Waiting for CNB build {sn} (status={status or 'pending'})...", flush=True)
        time.sleep(min(poll_interval, max(0.05, deadline - time.monotonic())))


def _write_summary(
    summary_path: str | None,
    *,
    tag: str,
    release_count: int,
    sn: str | None,
    build_url: str | None,
    final_status: str,
    check: bool,
) -> None:
    if not summary_path:
        return
    lines = [
        "### CNB Mirror Sync Summary",
        "",
        f"- **Mode**: `{'check-only' if check else final_status}`",
        f"- **Target Tag**: `{tag or 'all published releases'}` ({release_count} release(s) in manifest)",
    ]
    if sn:
        lines.append(f"- **CNB Build SN**: `{sn}`")
    if build_url:
        lines.append(f"- **CNB Build Logs**: {build_url}")
    lines.extend([
        f"- **CNB Releases**: {CNB_REPOSITORY_URL}/-/releases",
        "",
    ])
    with Path(summary_path).open("a", encoding="utf-8") as handle:
        handle.write("\n".join(lines))


def trigger_mirror(
    *,
    tag: str = "",
    wait: bool = True,
    force: bool = False,
    check: bool = False,
    poll_interval: float = 10.0,
    wait_timeout: float = 1200.0,
    summary_out: str | None = None,
    api_base: str | None = None,
    slug: str = PROJECT_SLUG,
    token: str | None = None,
) -> dict:
    resolved_token = None if check else _resolve_trigger_token(token)
    if not check and not resolved_token:
        raise TriggerError("Set CNB_TRIGGER_TOKEN in the cnb-mirror environment")
    resolved_api = _api_base(api_base)
    mirrors = parse_github_mirrors_input(os.getenv("XMHUB_GITHUB_MIRRORS", "")) or list(DEFAULT_GITHUB_MIRROR_PREFIXES)
    manifest = collect_compact_manifest(tag=tag, extra_mirrors=mirrors)
    manifest_gz = encode_compact_manifest_gz(manifest)
    release_count = len(manifest["releases"])

    if check:
        _write_summary(
            summary_out,
            tag=tag,
            release_count=release_count,
            sn=None,
            build_url=None,
            final_status="check-only",
            check=True,
        )
        return {"releaseCount": release_count, "manifestEncoded": manifest_gz is not None}

    env: dict[str, str] = {
        "TARGET_TAG": tag,
        "FORCE_SYNC": "true" if force else "false",
        "XMHUB_GITHUB_MIRRORS": ",".join(mirrors),
    }
    if manifest_gz is not None:
        env["SYNC_MANIFEST_GZ"] = manifest_gz
    else:
        print("Compact manifest exceeds 24 KiB env limit; CNB will fetch release inventory from GitHub API directly.", flush=True)

    assert resolved_token is not None
    title = f"Mirror {tag}" if tag else "Mirror all releases"
    sn, build_url = start_cnb_build(
        api_base=resolved_api,
        slug=slug,
        token=resolved_token,
        title=title,
        env=env,
    )
    print(f"Started CNB mirror build {sn}: {build_url}", flush=True)

    final_status = "triggered"
    if wait:
        final_status = poll_cnb_build(
            api_base=resolved_api,
            slug=slug,
            sn=sn,
            token=resolved_token,
            build_url=build_url,
            poll_interval=poll_interval,
            wait_timeout=wait_timeout,
        )

    _write_summary(
        summary_out,
        tag=tag,
        release_count=release_count,
        sn=sn,
        build_url=build_url,
        final_status=final_status,
        check=False,
    )
    return {"sn": sn, "buildLogUrl": build_url, "status": final_status, "releaseCount": release_count}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", default="", help="Specific published GitHub release tag to sync")
    parser.add_argument("--no-wait", action="store_true", help="Exit immediately after triggering CNB build")
    parser.add_argument("--force", action="store_true", help="Ask CNB sync to re-verify and re-upload existing assets")
    parser.add_argument("--check", action="store_true", help="Collect manifest and verify configuration without triggering CNB")
    parser.add_argument("--poll-interval", type=float, default=10.0)
    parser.add_argument("--wait-timeout", type=float, default=1200.0)
    parser.add_argument("--summary-out", default=os.getenv("GITHUB_STEP_SUMMARY", ""))
    args = parser.parse_args(argv)
    trigger_mirror(
        tag=args.tag.strip(),
        wait=not args.no_wait,
        force=args.force,
        check=args.check,
        poll_interval=args.poll_interval,
        wait_timeout=args.wait_timeout,
        summary_out=args.summary_out.strip() or None,
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (TriggerError, OSError, ValueError) as exc:
        sys.exit(str(exc))

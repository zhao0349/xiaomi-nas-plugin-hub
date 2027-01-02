"""Tests for self-contained CNB mirror sync (OpenAPI upload, verification, and minimal main)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import threading
import zipfile
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

from hub.manifest import catalog_document
from hub.signing import ensure_signing_key, public_key_der_sha256, sign_detached
from hub.stable_release import build_stable_release
from scripts import cnb_mirror_sync as sync
from tests._helpers import REPO_ROOT, start_test_server


def _git(cwd: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=cwd, text=True, encoding="utf-8").strip()


class _FakeCNBServer:
    def __init__(self, expected_token: str) -> None:
        self.expected_token = expected_token
        self.releases_by_tag: dict[str, dict] = {}
        self.releases_by_id: dict[str, dict] = {}
        self.pending_uploads: dict[str, tuple[str, str, int, bytes | None]] = {}
        self.put_auth_headers: list[str | None] = []
        self.upload_calls: list[tuple[str, str]] = []
        self.next_id = 1
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def _auth_ok(self) -> bool:
                return self.headers.get("Authorization") == f"Bearer {fixture.expected_token}"

            def _send_json(self, status: int, data) -> None:
                body = b"" if data is None else json.dumps(data).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if body:
                    self.wfile.write(body)

            def do_GET(self):
                if not self._auth_ok():
                    self._send_json(401, {"error": "unauthorized"})
                    return
                path = self.path.split("?", 1)[0]
                if path.endswith("/-/releases"):
                    self._send_json(200, list(fixture.releases_by_tag.values()))
                    return
                if "/-/releases/tags/" in path:
                    tag = path.rsplit("/-/releases/tags/", 1)[1]
                    rel = fixture.releases_by_tag.get(tag)
                    if rel is None:
                        self._send_json(404, {"error": "not found"})
                    else:
                        self._send_json(200, rel)
                    return
                self._send_json(404, {"error": "unknown"})

            def do_POST(self):
                if not self._auth_ok():
                    self._send_json(401, {"error": "unauthorized"})
                    return
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b"{}"
                payload = json.loads(raw.decode("utf-8")) if raw else {}
                path, _, query = self.path.partition("?")
                if path.endswith("/-/releases"):
                    rid = str(fixture.next_id)
                    fixture.next_id += 1
                    tag = payload["tag_name"]
                    if payload.get("make_latest") == "true":
                        for existing in fixture.releases_by_tag.values():
                            existing["is_latest"] = False
                    rel = {
                        "id": rid,
                        "tag_name": tag,
                        "name": payload.get("name") or tag,
                        "body": payload.get("body") or "",
                        "draft": bool(payload.get("draft")),
                        "prerelease": bool(payload.get("prerelease")),
                        "is_latest": payload.get("make_latest") == "true",
                        "assets": [],
                    }
                    fixture.releases_by_tag[tag] = rel
                    fixture.releases_by_id[rid] = rel
                    self._send_json(201, rel)
                    return
                if path.endswith("/asset-upload-url"):
                    rid = path.rsplit("/", 2)[1]
                    name = payload["asset_name"]
                    size = payload["size"]
                    tok = f"tok-{rid}-{name}"
                    fixture.pending_uploads[tok] = (rid, name, size, None)
                    base = f"http://127.0.0.1:{fixture.httpd.server_port}"
                    self._send_json(
                        201,
                        {
                            "expires_in_sec": 300,
                            "upload_url": f"{base}/cos-upload/{tok}",
                            "verify_url": f"/{sync.PROJECT}/-/releases/{rid}/asset-upload-confirmation/{tok}/{name}",
                        },
                    )
                    return
                if "/asset-upload-confirmation/" in path:
                    if "ttl=0" not in query:
                        self._send_json(400, {"error": "expected ttl=0"})
                        return
                    tok = path.split("/asset-upload-confirmation/", 1)[1].split("/", 1)[0]
                    rid, name, expected_size, uploaded_bytes = fixture.pending_uploads.pop(tok)
                    assert uploaded_bytes is not None and len(uploaded_bytes) == expected_size
                    rel = fixture.releases_by_id[rid]
                    digest = hashlib.sha256(uploaded_bytes).hexdigest()
                    rel["assets"] = [a for a in rel["assets"] if a["name"] != name]
                    rel["assets"].append({
                        "id": f"asset-{rid}-{name}",
                        "name": name,
                        "size": len(uploaded_bytes),
                        "expired_at": "",
                        "hash_algo": "sha256",
                        "hash_value": digest,
                    })
                    fixture.upload_calls.append((rel["tag_name"], name))
                    self._send_json(200, {"ok": True})
                    return
                self._send_json(404, {"error": "unknown post"})

            def do_PATCH(self):
                if not self._auth_ok():
                    self._send_json(401, {"error": "unauthorized"})
                    return
                length = int(self.headers.get("Content-Length") or 0)
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                rid = self.path.rsplit("/", 1)[1]
                rel = fixture.releases_by_id[rid]
                for key in ("name", "body", "prerelease"):
                    if key in payload:
                        rel[key] = payload[key]
                if payload.get("make_latest") == "true":
                    for existing in fixture.releases_by_tag.values():
                        existing["is_latest"] = False
                    rel["is_latest"] = True
                self._send_json(200, None)

            def do_PUT(self):
                fixture.put_auth_headers.append(self.headers.get("Authorization"))
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length)
                tok = self.path.rsplit("/", 1)[1]
                rid, name, size, _ = fixture.pending_uploads[tok]
                fixture.pending_uploads[tok] = (rid, name, size, body)
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *_):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        start_test_server(self.httpd)
        self.base_url = f"http://127.0.0.1:{self.httpd.server_port}"

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def _loopback_opener(redirect_handler):
    opener = build_opener(ProxyHandler({}), redirect_handler)
    original_open = opener.open

    def open_loopback_only(fullurl, *args, **kwargs):
        parsed = urlsplit(fullurl.full_url if isinstance(fullurl, Request) else fullurl)
        if parsed.scheme != "http" or parsed.hostname != "127.0.0.1":
            raise AssertionError("CNB test fixture attempted non-loopback HTTP")
        return original_open(fullurl, *args, **kwargs)

    # Redirect requests enter the same opener, so the check applies on every hop.
    opener.open = open_loopback_only
    return opener


class CnbMirrorSyncTest(unittest.TestCase):
    def setUp(self):
        # Keep the local bare repositories local even with a developer's url rewriting
        # settings. No remote Git protocol is needed by any test in this class.
        patches = (
            mock.patch.dict(os.environ, {
                "GIT_ALLOW_PROTOCOL": "file",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_NOSYSTEM": "1",
            }),
            mock.patch.object(sync, "API_OPENER", _loopback_opener(sync.NoRedirect())),
            mock.patch.object(sync, "PUBLIC_OPENER", _loopback_opener(sync.PublicRedirect())),
        )
        for fixture_patch in patches:
            fixture_patch.start()
            self.addCleanup(fixture_patch.stop)

    def test_offline_transport_rejects_non_fixture_hosts(self):
        # The call must fail before doing any DNS lookup or opening a socket.
        for opener in (sync.API_OPENER, sync.PUBLIC_OPENER):
            with self.assertRaisesRegex(AssertionError, "non-loopback HTTP"):
                opener.open("https://example.invalid/test")
        self.assertEqual(os.environ["GIT_ALLOW_PROTOCOL"], "file")

    def test_configured_github_mirrors_rejects_invalid_and_allows_up_to_three(self):
        self.assertEqual(
            sync.configured_github_mirrors(["https://ghfast.top/", "https://gh-proxy.org"]),
            ["https://ghfast.top", "https://gh-proxy.org"],
        )
        for bad in (
            ["http://ghfast.top"],
            ["https://127.0.0.1"],
            ["https://github.com"],
            ["https://cnb.cool"],
            ["https://a.example", "https://b.example", "https://c.example", "https://d.example"],
        ):
            with self.subTest(bad=bad), self.assertRaises(sync.MirrorError):
                sync.configured_github_mirrors(bad)

    def test_download_source_asset_supports_range_fallback_and_mirror_prefixes(self):
        small_payload = b"hello-cnb-small-asset"
        small_digest = "sha256:" + hashlib.sha256(small_payload).hexdigest()
        large_payload = b"R" * (sync.RANGE_THRESHOLD + 512)
        large_digest = "sha256:" + hashlib.sha256(large_payload).hexdigest()
        saw_urls = []
        range_requests = 0

        class AssetHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                nonlocal range_requests
                saw_urls.append(self.path)
                if self.path == "/origin/small.mihub":
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(small_payload)))
                    self.end_headers()
                    self.wfile.write(b"corrupted" + b"x" * (len(small_payload) - 9))
                    return
                if self.path.startswith("/mirror/") and self.path.endswith("/origin/small.mihub"):
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(small_payload)))
                    self.end_headers()
                    self.wfile.write(small_payload)
                    return
                if self.path == "/origin/large.tar.gz":
                    rng = self.headers.get("Range")
                    if rng and rng.startswith("bytes="):
                        range_requests += 1
                        s_str, e_str = rng[6:].split("-", 1)
                        start, end = int(s_str), int(e_str)
                        chunk = large_payload[start : end + 1]
                        self.send_response(206)
                        self.send_header("Content-Range", f"bytes {start}-{end}/{len(large_payload)}")
                        self.send_header("Content-Length", str(len(chunk)))
                        self.end_headers()
                        self.wfile.write(chunk)
                        return
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(large_payload)))
                    self.end_headers()
                    self.wfile.write(large_payload)
                    return
                self.send_error(404)

            def log_message(self, *_):
                pass

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), AssetHandler)
        start_test_server(httpd)
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        base = f"http://127.0.0.1:{httpd.server_port}"

        with tempfile.TemporaryDirectory() as tmp:
            dest_small = Path(tmp) / "small.mihub"
            sync.download_source_asset(
                f"{base}/origin/small.mihub",
                {"name": "small.mihub", "size": len(small_payload), "digest": small_digest},
                dest_small,
                mirrors=[f"{base}/mirror"],
            )
            self.assertEqual(dest_small.read_bytes(), small_payload)
            self.assertIn(f"/mirror/{base}/origin/small.mihub", saw_urls)

            dest_large = Path(tmp) / "large.tar.gz"
            sync.download_source_asset(
                f"{base}/origin/large.tar.gz",
                {"name": "large.tar.gz", "size": len(large_payload), "digest": large_digest},
                dest_large,
            )
            self.assertEqual(dest_large.read_bytes(), large_payload)
            self.assertGreaterEqual(range_requests, 2)

    @unittest.skipUnless(shutil.which("git") is not None and shutil.which("openssl") is not None, "git and openssl required")
    def test_run_sync_and_bootstrap_main_with_local_git_and_cnb_openapi(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            priv, pub = work / "release.key", work / "release.pub"
            fp = ensure_signing_key(priv, pub, create=True)

            # Build signed asset payloads for v1.1.0, v1.3.4, and plugin-devicemanager-v1.0.0.
            v110_pem = pub.read_bytes()
            hub_archive = work / "xmhub-bootstrap.tar.gz"
            hub_archive.write_bytes(b"\x1f\x8b" + b"H" * 128)
            hub_sig = work / "xmhub-bootstrap.tar.gz.sig"
            sign_detached(hub_archive, priv, hub_sig)
            stable_json = work / "hub-release.json"
            stable_json.write_bytes(build_stable_release("1.3.4", hub_archive))
            stable_sig = work / "hub-release.json.sig"
            sign_detached(stable_json, priv, stable_sig)

            plugin_mihub = work / "devicemanager-1.0.0.mihub"
            with zipfile.ZipFile(plugin_mihub, "w") as envelope:
                envelope.writestr("package.zip", b"bundle")
                envelope.writestr("package.sig", b"test signature")
            icon_bytes = b"\x89PNG\r\n\x1a\n" + b"I" * 32
            cat_doc = catalog_document(
                [
                    {
                        "id": "devicemanager",
                        "name": "设备管家",
                        "version": "1.0.0",
                        "category": "monitoring",
                        "categoryLabel": "系统监控",
                        "summary": "demo",
                        "pluginId": 1,
                        "port": 9001,
                        "uiKey": "devicemanager",
                        "bundle": "bundles/devicemanager-1.0.0.bundle.zip",
                        "signature": "bundles/devicemanager-1.0.0.bundle.zip.sig",
                        "releaseTag": "plugins",
                        "assetName": "devicemanager-1.0.0.mihub",
                        "assetSize": len(plugin_mihub.read_bytes()),
                        "sha256": hashlib.sha256(b"bundle").hexdigest(),
                        "icon": "icons/devicemanager.png",
                        "iconSha256": hashlib.sha256(icon_bytes).hexdigest(),
                        "channel": "stable",
                    }
                ],
                1700000000,
                github_mirrors=["https://ghfast.top"],
            )
            cat_json = work / "catalog.json"
            cat_json.write_text(json.dumps(cat_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
            cat_sig = work / "catalog.json.sig"
            sign_detached(cat_json, priv, cat_sig)

            # Seed local GitHub bare repository with main, catalog, and hub-stable.
            gh_bare = work / "github.git"
            _git(work, "init", "--bare", str(gh_bare))
            gh_tree = work / "gh-work"
            _git(work, "clone", str(gh_bare), str(gh_tree))
            _git(gh_tree, "config", "user.name", "Tester")
            _git(gh_tree, "config", "user.email", "tester@example.invalid")
            _git(gh_tree, "config", "core.autocrlf", "false")
            _git(gh_tree, "checkout", "-b", "main")
            (gh_tree / "README.md").write_text("# Xiaomi NAS Plugin Hub\n\n[指南](docs/INSTALL.md)\n", encoding="utf-8")
            (gh_tree / "LICENSE").write_text("GPLv3\n", encoding="utf-8")
            (gh_tree / "COPYING.md").write_text("Copy\n", encoding="utf-8")
            (gh_tree / "install.sh").write_text("#!/bin/sh\necho ok\n", encoding="utf-8", newline="\n")
            (gh_tree / ".cnb.yml").write_text((REPO_ROOT / ".cnb.yml").read_text(encoding="utf-8"), encoding="utf-8")
            (gh_tree / ".github").mkdir()
            shutil.copyfile(pub, gh_tree / sync.OFFICIAL_PUBLIC_KEY_REL)
            (gh_tree / "scripts").mkdir()
            shutil.copyfile(REPO_ROOT / "scripts/cnb_mirror_sync.py", gh_tree / "scripts/cnb_mirror_sync.py")
            shutil.copyfile(REPO_ROOT / "scripts/cnb_mirror_api.py", gh_tree / "scripts/cnb_mirror_api.py")
            shutil.copyfile(REPO_ROOT / "scripts/cnb_mirror_releases.py", gh_tree / "scripts/cnb_mirror_releases.py")
            (gh_tree / "hub").mkdir()
            (gh_tree / "hub/secret.py").write_text("should_not_mirror = True\n", encoding="utf-8")
            _git(gh_tree, "add", ".")
            _git(gh_tree, "update-index", "--chmod=+x", "install.sh")
            _git(gh_tree, "commit", "-m", "main")
            _git(gh_tree, "push", "origin", "main")

            _git(gh_tree, "checkout", "--orphan", "catalog")
            _git(gh_tree, "rm", "-rf", ".")
            (gh_tree / "icons").mkdir()
            (gh_tree / "icons/devicemanager.png").write_bytes(icon_bytes)
            shutil.copyfile(cat_json, gh_tree / "catalog.json")
            shutil.copyfile(cat_sig, gh_tree / "catalog.json.sig")
            _git(gh_tree, "add", ".")
            _git(gh_tree, "commit", "-m", "catalog")
            _git(gh_tree, "push", "origin", "catalog")

            _git(gh_tree, "checkout", "--orphan", "hub-stable")
            _git(gh_tree, "rm", "-rf", ".")
            shutil.copyfile(stable_json, gh_tree / "hub-release.json")
            shutil.copyfile(stable_sig, gh_tree / "hub-release.json.sig")
            _git(gh_tree, "add", ".")
            _git(gh_tree, "commit", "-m", "hub-stable")
            _git(gh_tree, "push", "origin", "hub-stable")

            # Seed local CNB bare repo and fake CNB OpenAPI server.
            cnb_bare = work / "cnb.git"
            _git(work, "init", "--bare", str(cnb_bare))
            cnb_server = _FakeCNBServer("cnb-secret-tok")
            self.addCleanup(cnb_server.close)

            # Test bootstrap-main first.
            checkout_copy = work / "checkout"
            _git(work, "clone", "-b", "main", str(gh_bare), str(checkout_copy))
            boot_tree = sync.bootstrap_main(
                source_root=checkout_copy,
                cnb_remote=str(cnb_bare),
                token="cnb-secret-tok",
                expected_pub_sha256=fp,
            )
            self.assertTrue(boot_tree)
            self.assertIn("README.md", _git(cnb_bare, "ls-tree", "-r", "--name-only", "refs/heads/main"))

            asset_blobs = {
                "repository-public.pem": v110_pem,
                "xmhub-bootstrap.tar.gz": hub_archive.read_bytes(),
                "xmhub-bootstrap.tar.gz.sig": hub_sig.read_bytes(),
                "hub-release.json": stable_json.read_bytes(),
                "hub-release.json.sig": stable_sig.read_bytes(),
                "devicemanager-1.0.0.mihub": plugin_mihub.read_bytes(),
            }
            manifest_doc = {
                "schemaVersion": 1,
                "repository": sync.PROJECT,
                "githubMirrors": ["https://ghfast.top"],
                "releases": [
                    {
                        "tag_name": "v1.1.0",
                        "name": "v1.1.0",
                        "prerelease": False,
                        "published_at": "2026-01-01T00:00:00Z",
                        "assets": [
                            {
                                "name": "repository-public.pem",
                                "size": len(v110_pem),
                                "digest": "sha256:" + hashlib.sha256(v110_pem).hexdigest(),
                                "browser_download_url": f"{sync.GITHUB}/releases/download/v1.1.0/repository-public.pem",
                            }
                        ],
                    },
                    {
                        "tag_name": "v1.3.4",
                        "name": "Hub 1.3.4",
                        "prerelease": False,
                        "published_at": "2026-06-01T00:00:00Z",
                        "assets": [
                            {
                                "name": n,
                                "size": len(asset_blobs[n]),
                                "digest": "sha256:" + hashlib.sha256(asset_blobs[n]).hexdigest(),
                                "browser_download_url": f"{sync.GITHUB}/releases/download/v1.3.4/{n}",
                            }
                            for n in ("xmhub-bootstrap.tar.gz", "xmhub-bootstrap.tar.gz.sig")
                        ],
                    },
                    {
                        "tag_name": "plugins",
                        "name": "First-Party Plugins",
                        "prerelease": False,
                        "published_at": "2026-06-02T00:00:00Z",
                        "assets": [
                            {
                                "name": "devicemanager-1.0.0.mihub",
                                "size": len(plugin_mihub.read_bytes()),
                                "digest": "sha256:" + hashlib.sha256(plugin_mihub.read_bytes()).hexdigest(),
                                "browser_download_url": f"{sync.GITHUB}/releases/download/plugins/devicemanager-1.0.0.mihub",
                            }
                        ],
                    },
                ],
            }
            manifest_file = work / "manifest.json"
            manifest_file.write_text(json.dumps(manifest_doc), encoding="utf-8")

            def fake_fetch_gh(repo_dir: Path, branch: str, *, mirrors=()):
                return sync.fetch_branch(repo_dir, str(gh_bare), branch)

            def fake_download(source_url: str, asset: dict, dest: Path, *, mirrors=()):
                body = asset_blobs[asset["name"]]
                self.assertEqual(asset["size"], len(body))
                self.assertEqual(asset["digest"], "sha256:" + hashlib.sha256(body).hexdigest())
                dest.write_bytes(body)

            def fake_head(r: Path, rem: str, b: str, **_kw):
                if rem == f"{sync.GITHUB}.git":
                    target = str(gh_bare)
                else:
                    self.assertEqual(rem, str(cnb_bare))
                    target = rem
                out = subprocess.run(
                    ["git", "-C", str(r), "ls-remote", "--refs", target, f"refs/heads/{b}"],
                    capture_output=True,
                    text=True,
                    check=True,
                ).stdout.split()
                return out[0] if out else None

            with mock.patch.object(sync, "fetch_github_branch", side_effect=fake_fetch_gh), \
                    mock.patch.object(sync, "download_source_asset", side_effect=fake_download), \
                    mock.patch.object(sync, "head", side_effect=fake_head):
                summary = sync.run_sync(
                    manifest_file=manifest_file,
                    public_key=pub,
                    expected_pub_sha256=fp,
                    api_base=cnb_server.base_url,
                    slug=sync.PROJECT,
                    cnb_remote=str(cnb_bare),
                    token="cnb-secret-tok",
                )

            self.assertEqual(summary["releaseCount"], 3)
            self.assertEqual(summary["stableTag"], "v1.3.4")
            self.assertTrue(all(h is None for h in cnb_server.put_auth_headers), cnb_server.put_auth_headers)
            self.assertTrue(cnb_server.releases_by_tag["v1.3.4"]["is_latest"])
            self.assertFalse(cnb_server.releases_by_tag["plugins"]["is_latest"])
            self.assertIn("cnb-mirror-verified:v1", cnb_server.releases_by_tag["v1.3.4"]["body"])

            main_files = set(_git(cnb_bare, "ls-tree", "-r", "--name-only", "refs/heads/main").splitlines())
            self.assertEqual(
                main_files,
                {
                    "README.md",
                    "LICENSE",
                    "COPYING.md",
                    ".cnb.yml",
                    ".github/release-signing.pub",
                    "install.sh",
                    "scripts/cnb_mirror_sync.py",
                    "scripts/cnb_mirror_api.py",
                    "scripts/cnb_mirror_releases.py",
                },
            )
            self.assertTrue(_git(cnb_bare, "ls-tree", "refs/heads/main", "install.sh").startswith("100755 "))
            cnb_readme = _git(cnb_bare, "show", "refs/heads/main:README.md")
            self.assertIn(f"{sync.CNB_WEB}/-/releases/tag/v1.3.4", cnb_readme)
            self.assertIn(f"{sync.GITHUB}/blob/main/docs/INSTALL.md", cnb_readme)

            # Second sync skips already-verified attachments cleanly.
            uploads_before = len(cnb_server.upload_calls)
            with mock.patch.object(sync, "fetch_github_branch", side_effect=fake_fetch_gh), \
                    mock.patch.object(sync, "download_source_asset", side_effect=fake_download), \
                    mock.patch.object(sync, "head", side_effect=fake_head):
                sync.run_sync(
                    manifest_file=manifest_file,
                    public_key=pub,
                    expected_pub_sha256=fp,
                    api_base=cnb_server.base_url,
                    slug=sync.PROJECT,
                    cnb_remote=str(cnb_bare),
                    token="cnb-secret-tok",
                )
            self.assertEqual(len(cnb_server.upload_calls), uploads_before)

            # Tampered catalog signature must fail closed before touching CNB.
            _git(gh_tree, "checkout", "catalog")
            (gh_tree / "catalog.json.sig").write_bytes(b"corrupted")
            _git(gh_tree, "add", "catalog.json.sig")
            _git(gh_tree, "commit", "-m", "bad sig")
            _git(gh_tree, "push", "origin", "catalog")
            with mock.patch.object(sync, "fetch_github_branch", side_effect=fake_fetch_gh), \
                    mock.patch.object(sync, "head", side_effect=fake_head):
                with self.assertRaisesRegex(sync.MirrorError, "Signature verification failed"):
                    sync.run_sync(
                        manifest_file=manifest_file,
                        public_key=pub,
                        expected_pub_sha256=fp,
                        api_base=cnb_server.base_url,
                        slug=sync.PROJECT,
                        cnb_remote=str(cnb_bare),
                        token="cnb-secret-tok",
                    )

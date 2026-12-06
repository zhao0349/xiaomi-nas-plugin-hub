"""Tests for zero-secret Gitee Go workflow rendering, asset fetching, and hybrid mirror sync."""

import ast
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from hub import stable_release
from hub.signing import ensure_signing_key, sign_detached
from scripts import gitee_go_fetch
from scripts import mirror_gitee_release as mirror_release
from scripts import mirror_gitee_repository as mirror_repo
from scripts import prepare_gitee_mirror_trigger as trigger


def _check_python_39_ast(source_text, filename):
    tree = ast.parse(source_text, filename=filename)
    has_future_annotations = any(
        isinstance(node, ast.ImportFrom) and node.module == "__future__"
        and any(alias.name == "annotations" for alias in node.names)
        for node in tree.body
    )
    for node in ast.walk(tree):
        if hasattr(ast, "Match") and isinstance(node, ast.Match):
            raise AssertionError(f"{filename}: match/case requires Python 3.10+")
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            if node.value.id == "datetime" and node.attr == "UTC":
                raise AssertionError(f"{filename}: datetime.UTC requires Python 3.11+")
        if isinstance(node, ast.Call):
            for kw in node.keywords:
                if kw.arg == "strict" and isinstance(node.func, ast.Name) and node.func.id == "zip":
                    raise AssertionError(f"{filename}: zip(..., strict=...) requires Python 3.10+")
        if not has_future_annotations and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.AnnAssign)):
            annotations = []
            if isinstance(node, ast.AnnAssign):
                annotations.append(node.annotation)
            else:
                if node.returns is not None:
                    annotations.append(node.returns)
                for arg in node.args.posonlyargs + node.args.args + node.args.kwonlyargs:
                    if arg.annotation is not None:
                        annotations.append(arg.annotation)
            for ann in annotations:
                for sub in ast.walk(ann):
                    if isinstance(sub, ast.BinOp) and isinstance(sub.op, ast.BitOr):
                        raise AssertionError(f"{filename}: un-postponed union annotation requires Python 3.10+")


class GiteeGoMirrorTriggerTests(unittest.TestCase):
    def test_render_gitee_go_workflow_handles_zero_single_and_multiple_releases_safely(self):
        empty_yml = trigger.render_gitee_go_workflow([]).decode("utf-8")
        self.assertIn("precise:\n        - mirror-sync", empty_yml)
        self.assertIn('pythonVersion: "3.9"', empty_yml)
        self.assertIn("python3 -u scripts/gitee_go_fetch.py", empty_yml)
        self.assertNotIn("step: release@gitee", empty_yml)
        self.assertNotIn("- main", empty_yml)

        rels = [
            {
                "tag_name": "plugin-demo-v1.0.0",
                "name": 'Demo "Quote": 测试插件 1.0',
                "prerelease": True,
                "assets": [{"name": "demo-1.0.0.mihub"}],
            },
            {
                "tag_name": "v1.3.3",
                "name": "Hub 1.3.3",
                "prerelease": False,
                "assets": [
                    {"name": "xmhub-bootstrap.tar.gz"},
                    {"name": "xmhub-bootstrap.tar.gz.sig"},
                ],
            },
        ]
        multi_yml = trigger.render_gitee_go_workflow(rels).decode("utf-8")
        self.assertIn('releaseName: "Demo \\"Quote\\": 测试插件 1.0"', multi_yml)
        self.assertIn("prerelease: true", multi_yml)
        self.assertIn("dependsOn: fetch_assets", multi_yml)
        self.assertIn("dependsOn: release_0", multi_yml)
        self.assertIn('"./release-assets/plugin-demo-v1.0.0/demo-1.0.0.mihub"', multi_yml)
        self.assertIn('"./release-assets/v1.3.3/xmhub-bootstrap.tar.gz"', multi_yml)
        self.assertIn('"./release-assets/v1.3.3/xmhub-bootstrap.tar.gz.sig"', multi_yml)
        self.assertIn("allowUpdate: true", multi_yml)

    def test_gitee_go_fetch_isolated_zero_token_range_and_mirror_fallback(self):
        payload_ok = b"".join(bytes([(i * 19) % 251]) * 1024 for i in range(96))
        payload_fallback = b"".join(bytes([(i * 31) % 241]) * 1024 for i in range(96))
        tag_ok = "plugin-a-v1.0.0"
        name_ok = "a-1.0.0.mihub"
        tag_fb = "plugin-b-v2.0.0"
        name_fb = "b-2.0.0.mihub"
        state = {"range_hits": 0, "lock": threading.Lock()}

        class FetchServer(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_GET(self):
                if self.path == f"/github/{mirror_release.PROJECT}/releases/download/{tag_ok}/{name_ok}":
                    with state["lock"]:
                        state["range_hits"] += 1
                    rng = self.headers.get("Range")
                    if rng and rng.startswith("bytes="):
                        s, e = rng[6:].split("-", 1)
                        start = int(s)
                        end = int(e) if e else len(payload_ok) - 1
                        chunk = payload_ok[start:end + 1]
                        self.send_response(206)
                        self.send_header("Content-Range", f"bytes {start}-{end}/{len(payload_ok)}")
                        self.send_header("Content-Length", str(len(chunk)))
                        self.end_headers()
                        self.wfile.write(chunk)
                        return
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(payload_ok)))
                    self.end_headers()
                    self.wfile.write(payload_ok)
                    return

                if self.path == f"/github/{mirror_release.PROJECT}/releases/download/{tag_fb}/{name_fb}":
                    self.send_response(503)
                    self.end_headers()
                    return

                if self.path.startswith("/bad-mirror/"):
                    tampered = b"Z" * len(payload_fallback)
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(tampered)))
                    self.end_headers()
                    self.wfile.write(tampered)
                    return

                if self.path.startswith("/good-mirror/"):
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(payload_fallback)))
                    self.end_headers()
                    self.wfile.write(payload_fallback)
                    return

                self.send_response(404)
                self.end_headers()

        server = ThreadingHTTPServer(("127.0.0.1", 0), FetchServer)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base_url = f"http://127.0.0.1:{server.server_port}"
        try:
            with tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                manifest = {
                    "schemaVersion": 1,
                    "repository": mirror_release.PROJECT,
                    "requestId": "req-fetch-1",
                    "githubMirrors": ["https://unused.invalid"],
                    "releases": [
                        {
                            "tag_name": tag_ok,
                            "assets": [{
                                "name": name_ok, "size": len(payload_ok),
                                "digest": "sha256:" + hashlib.sha256(payload_ok).hexdigest(),
                                "state": "uploaded",
                                "browser_download_url": f"https://github.com/{mirror_release.PROJECT}/releases/download/{tag_ok}/{name_ok}",
                            }],
                        },
                        {
                            "tag_name": tag_fb,
                            "assets": [{
                                "name": name_fb, "size": len(payload_fallback),
                                "digest": "sha256:" + hashlib.sha256(payload_fallback).hexdigest(),
                                "state": "uploaded",
                                "browser_download_url": f"https://github.com/{mirror_release.PROJECT}/releases/download/{tag_fb}/{name_fb}",
                            }],
                        },
                    ],
                }
                manifest_path = base / "sync-request.json"
                manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
                out_dir = base / "release-assets"

                orig_urlopen = mirror_release.PUBLIC.open

                def route_public(req, *args, **kwargs):
                    url = req.full_url if hasattr(req, "full_url") else str(req)
                    if url.startswith("https://github.com/"):
                        rewritten = f"{base_url}/github/" + url.split("https://github.com/", 1)[1]
                        req = mirror_release.Request(rewritten, headers=dict(req.header_items()))
                    return orig_urlopen(req, *args, **kwargs)

                with patch.dict("os.environ", {}, clear=True), \
                        patch.object(mirror_release, "RANGE_THRESHOLD", 32 * 1024), \
                        patch.object(mirror_release, "RANGE_CHUNK", 32 * 1024), \
                        patch.object(mirror_release, "configured_github_mirrors",
                                     return_value=[f"{base_url}/bad-mirror", f"{base_url}/good-mirror"]), \
                        patch.object(mirror_release.PUBLIC, "open", side_effect=route_public):
                    fetched = gitee_go_fetch.fetch_pending_assets(manifest_path, out_dir)

                self.assertEqual(len(fetched), 2)
                self.assertEqual((out_dir / tag_ok / name_ok).read_bytes(), payload_ok)
                self.assertEqual((out_dir / tag_fb / name_fb).read_bytes(), payload_fallback)
                self.assertGreaterEqual(state["range_hits"], 4)

                # Empty releases produces .keep placeholder cleanly.
                empty_manifest = base / "empty.json"
                empty_manifest.write_text(json.dumps({
                    "schemaVersion": 1, "repository": mirror_release.PROJECT,
                    "requestId": "req-empty", "releases": [],
                }), encoding="utf-8")
                empty_out = base / "empty-assets"
                self.assertEqual(gitee_go_fetch.fetch_pending_assets(empty_manifest, empty_out), [])
                self.assertTrue((empty_out / ".keep").is_file())
        finally:
            server.shutdown()
            server.server_close()

    def test_hybrid_prepare_polls_gitee_go_then_verifies_receipts_and_promotes_branches(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            source = base / "source.git"
            target = base / "target.git"
            checkout = base / "gitee-go-checkout"
            summary_file = base / "summary.md"
            for repo in (source, target):
                repo.mkdir()
                mirror_repo.git(repo, "init", "-q", "-b", "main", *([] if repo == source else ["--bare"]))

            mirror_repo.git(source, "config", "core.autocrlf", "false")
            mirror_repo.git(source, "config", "user.name", "Fixture")
            mirror_repo.git(source, "config", "user.email", "test@example.test")
            (source / "README.md").write_text("# Hub\n\n[Install](docs/INSTALL.md) [License](LICENSE)\n", encoding="utf-8")
            (source / "LICENSE").write_bytes(b"Apache-2.0\n")
            mirror_repo.git(source, "add", ".")
            mirror_repo.git(source, "commit", "-qm", "Main source")

            private, public = base / "release.key", base / "release.pub"
            ensure_signing_key(private, public, create=True)

            plugin_tag = "plugin-demo-v1.2.0"
            plugin_name = "demo-1.2.0.mihub"
            plugin_bytes = b"".join(bytes([(i * 23) % 253]) * 1024 for i in range(96))

            mirror_repo.git(source, "switch", "--quiet", "--orphan", "catalog")
            (source / "icons").mkdir()
            icon = source / "icons" / "demo.png"
            icon.write_bytes(b"png-bytes")
            entry = {
                "id": "demo", "version": "1.2.0", "icon": "icons/demo.png", "sha256": "a" * 64,
                "iconSha256": hashlib.sha256(icon.read_bytes()).hexdigest(),
                "bundle": "bundles/demo.zip", "signature": "bundles/demo.sig",
                "releaseTag": plugin_tag, "assetName": plugin_name, "assetSize": len(plugin_bytes),
            }
            (source / "catalog.json").write_text(json.dumps({"schemaVersion": 1, "packages": [entry]}), encoding="utf-8")
            sign_detached(source / "catalog.json", private, source / "catalog.json.sig")
            mirror_repo.git(source, "add", ".")
            mirror_repo.git(source, "commit", "-qm", "Signed catalog")

            mirror_repo.git(source, "switch", "--quiet", "--orphan", "hub-stable")
            hub_tag = "v1.3.3"
            bootstrap_bytes = b"bootstrap-tarball-payload"
            archive_tmp = base / stable_release.ARCHIVE_NAME
            archive_tmp.write_bytes(bootstrap_bytes)
            (source / stable_release.MANIFEST_NAME).write_bytes(
                stable_release.build_stable_release("1.3.3", archive_tmp)
            )
            sign_detached(source / stable_release.MANIFEST_NAME, private, source / stable_release.SIGNATURE_NAME)
            mirror_repo.git(source, "add", ".")
            mirror_repo.git(source, "commit", "-qm", "Signed stable hub")

            gh_files = {
                f"/github/{mirror_release.PROJECT}/releases/download/{plugin_tag}/{plugin_name}": plugin_bytes,
                f"/github/{mirror_release.PROJECT}/releases/download/{hub_tag}/{stable_release.ARCHIVE_NAME}": bootstrap_bytes,
                f"/github/{mirror_release.PROJECT}/releases/download/{hub_tag}/{stable_release.MANIFEST_NAME}": (source / stable_release.MANIFEST_NAME).read_bytes(),
                f"/github/{mirror_release.PROJECT}/releases/download/{hub_tag}/{stable_release.SIGNATURE_NAME}": (source / stable_release.SIGNATURE_NAME).read_bytes(),
            }

            github_releases = [
                {
                    "id": 10, "tag_name": hub_tag, "name": "Hub 1.3.3", "body": "Hub release",
                    "prerelease": False, "draft": False, "published_at": "2026-12-04T10:00:00Z",
                    "assets": [
                        {
                            "name": name, "size": len(raw),
                            "digest": "sha256:" + hashlib.sha256(raw).hexdigest(),
                            "state": "uploaded",
                            "browser_download_url": f"https://github.com/{mirror_release.PROJECT}/releases/download/{hub_tag}/{name}",
                        }
                        for name, raw in [
                            (stable_release.ARCHIVE_NAME, bootstrap_bytes),
                            (stable_release.MANIFEST_NAME, (source / stable_release.MANIFEST_NAME).read_bytes()),
                            (stable_release.SIGNATURE_NAME, (source / stable_release.SIGNATURE_NAME).read_bytes()),
                        ]
                    ],
                },
                {
                    "id": 20, "tag_name": plugin_tag, "name": "Demo 1.2.0", "body": "Demo notes",
                    "prerelease": False, "draft": False, "published_at": "2026-12-05T01:00:00Z",
                    "assets": [
                        {
                            "name": plugin_name, "size": len(plugin_bytes),
                            "digest": "sha256:" + hashlib.sha256(plugin_bytes).hexdigest(),
                            "state": "uploaded",
                            "browser_download_url": f"https://github.com/{mirror_release.PROJECT}/releases/download/{plugin_tag}/{plugin_name}",
                        }
                    ],
                },
            ]

            gitee_state = {"releases": {}, "attachments": {}, "next_rid": 100, "next_aid": 500, "lock": threading.Lock()}

            class MockServer(BaseHTTPRequestHandler):
                def log_message(self, format, *args):
                    return

                def _send_json(self, code, payload):
                    raw = json.dumps(payload).encode("utf-8")
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

                def do_GET(self):
                    parsed = urlsplit(self.path)
                    if parsed.path in gh_files:
                        raw = gh_files[parsed.path]
                        rng = self.headers.get("Range")
                        if rng and rng.startswith("bytes="):
                            s, e = rng[6:].split("-", 1)
                            start = int(s)
                            end = int(e) if e else len(raw) - 1
                            chunk = raw[start:end + 1]
                            self.send_response(206)
                            self.send_header("Content-Range", f"bytes {start}-{end}/{len(raw)}")
                            self.send_header("Content-Length", str(len(chunk)))
                            self.end_headers()
                            self.wfile.write(chunk)
                            return
                        self.send_response(200)
                        self.send_header("Content-Length", str(len(raw)))
                        self.end_headers()
                        self.wfile.write(raw)
                        return

                    mirror_dl = re.fullmatch(r"/gitee-dl/releases/download/([^/]+)/([^/]+)", parsed.path)
                    if mirror_dl:
                        tag, fname = mirror_dl.group(1), mirror_dl.group(2)
                        with gitee_state["lock"]:
                            rel = gitee_state["releases"].get(tag)
                            raw = (gitee_state["attachments"].get(rel["id"], {}).get(fname) or {}).get("_bytes") if rel else None
                        if raw is None:
                            self.send_response(404)
                            self.end_headers()
                            return
                        self.send_response(200)
                        self.send_header("Content-Length", str(len(raw)))
                        self.end_headers()
                        self.wfile.write(raw)
                        return

                    if parsed.path == "/gitee-api/releases":
                        with gitee_state["lock"]:
                            rows = [dict(rel) for rel in gitee_state["releases"].values()]
                        self._send_json(200, rows)
                        return

                    rel_tag_m = re.fullmatch(r"/gitee-api/releases/tags/([^/]+)", parsed.path)
                    if rel_tag_m:
                        tag = rel_tag_m.group(1)
                        with gitee_state["lock"]:
                            rel = gitee_state["releases"].get(tag)
                        self._send_json(200, rel) if rel else self._send_json(404, {"message": "404"})
                        return

                    att_m = re.fullmatch(r"/gitee-api/releases/(\d+)/attach_files", parsed.path)
                    if att_m:
                        rid = int(att_m.group(1))
                        with gitee_state["lock"]:
                            rows = [
                                {k: v for k, v in att.items() if k != "_bytes"}
                                for att in gitee_state["attachments"].get(rid, {}).values()
                            ]
                        self._send_json(200, rows)
                        return

                    self._send_json(404, {"message": f"Unhandled GET {parsed.path}"})

                def do_POST(self):
                    length = int(self.headers.get("Content-Length", "0"))
                    body = self.rfile.read(length)
                    parsed = urlsplit(self.path)
                    if parsed.path == "/gitee-api/releases":
                        form = parse_qs(body.decode("utf-8"))
                        tag = form["tag_name"][0]
                        with gitee_state["lock"]:
                            rid = gitee_state["next_rid"]
                            gitee_state["next_rid"] += 1
                            rel = {
                                "id": rid,
                                "tag_name": tag,
                                "name": form["name"][0],
                                "body": form["body"][0],
                                "prerelease": form["prerelease"][0] == "true",
                            }
                            gitee_state["releases"][tag] = rel
                            gitee_state["attachments"][rid] = {}
                        self._send_json(201, rel)
                        return
                    self._send_json(404, {"message": f"Unhandled POST {parsed.path}"})

                def do_PATCH(self):
                    length = int(self.headers.get("Content-Length", "0"))
                    body = self.rfile.read(length)
                    m = re.fullmatch(r"/gitee-api/releases/(\d+)", urlsplit(self.path).path)
                    if not m:
                        self._send_json(404, {"message": "404"})
                        return
                    rid = int(m.group(1))
                    form = parse_qs(body.decode("utf-8"))
                    with gitee_state["lock"]:
                        rel = next(r for r in gitee_state["releases"].values() if r["id"] == rid)
                        rel["name"] = form["name"][0]
                        rel["body"] = form["body"][0]
                        rel["prerelease"] = form["prerelease"][0] == "true"
                    self._send_json(200, rel)

            server = ThreadingHTTPServer(("127.0.0.1", 0), MockServer)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base_url = f"http://127.0.0.1:{server.server_port}"

            orig_urlopen = mirror_release.PUBLIC.open

            def route_public(req, *args, **kwargs):
                url = req.full_url if hasattr(req, "full_url") else str(req)
                if url.startswith(f"https://github.com/{mirror_release.PROJECT}/releases/download/"):
                    rewritten = f"{base_url}/github/{mirror_release.PROJECT}" + url.split(mirror_release.PROJECT, 1)[1]
                    req = mirror_release.Request(rewritten, headers=dict(req.header_items()))
                return orig_urlopen(req, *args, **kwargs)

            def route_check_public(url, asset, output=None):
                prefix = str(target.with_suffix("")) + "/releases/download/"
                if url.startswith(prefix):
                    url = f"{base_url}/gitee-dl/releases/download/" + url[len(prefix):]
                return mirror_release.check_public(url, asset, output)

            # Simulate Gitee Go running build@python + release@gitee after mirror-sync is pushed.
            worker_error = []
            stop_worker = threading.Event()

            def simulated_gitee_go_runner():
                try:
                    while not stop_worker.is_set():
                        if mirror_repo.head(target, str(target), "mirror-sync"):
                            mirror_repo.git(base, "clone", "--quiet", "--branch", "mirror-sync", str(target), str(checkout))
                            files = {
                                line.decode("utf-8")
                                for line in mirror_repo.git(target, "ls-tree", "-r", "--name-only", "mirror-sync").splitlines()
                            }
                            self.assertEqual(
                                files,
                                {
                                    ".workflow/mirror-sync.yml",
                                    "scripts/__init__.py",
                                    "scripts/mirror_gitee_release.py",
                                    "scripts/gitee_go_fetch.py",
                                    "sync-payload/sync-request.json",
                                },
                            )
                            for py_rel in sorted(f for f in files if f.endswith(".py")):
                                _check_python_39_ast(
                                    mirror_repo.git(target, "show", f"mirror-sync:{py_rel}").decode("utf-8"),
                                    py_rel,
                                )
                            sub_env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(checkout)}
                            if os.name == "nt":
                                for win_var in ("SYSTEMROOT", "WINDIR", "SYSTEMDRIVE"):
                                    if win_var in os.environ:
                                        sub_env[win_var] = os.environ[win_var]
                            subprocess.run(
                                [sys.executable, "-I", "-c",
                                 "import sys; sys.path.insert(0, sys.argv[1]); import scripts.gitee_go_fetch",
                                 str(checkout)],
                                cwd=checkout,
                                env=sub_env,
                                check=True,
                            )
                            staged_out = checkout / "release-assets"
                            with patch.dict("os.environ", {}, clear=True), \
                                    patch.object(mirror_release.PUBLIC, "open", side_effect=route_public):
                                fetched = gitee_go_fetch.fetch_pending_assets(
                                    checkout / "sync-payload" / "sync-request.json", staged_out
                                )
                            # Simulate built-in release@gitee uploading the staged artifacts.
                            with gitee_state["lock"]:
                                for path in fetched:
                                    r_tag = path.parent.name
                                    fname = path.name
                                    rel = gitee_state["releases"][r_tag]
                                    rid = rel["id"]
                                    aid = gitee_state["next_aid"]
                                    gitee_state["next_aid"] += 1
                                    raw = path.read_bytes()
                                    gitee_state["attachments"][rid][fname] = {
                                        "id": aid,
                                        "name": fname,
                                        "size": len(raw),
                                        "browser_download_url": f"{base_url}/gitee-dl/releases/download/{r_tag}/{fname}",
                                        "_bytes": raw,
                                    }
                            return
                        time.sleep(0.05)
                except Exception as exc:
                    worker_error.append(exc)

            worker = threading.Thread(target=simulated_gitee_go_runner, daemon=True)
            worker.start()

            orig_pages = mirror_release.pages

            def route_pages(url, *, gitee_token=None):
                if url.startswith(mirror_release.GITHUB):
                    return iter(github_releases)
                return orig_pages(url, gitee_token=gitee_token)

            try:
                with (patch.object(mirror_repo, "GITHUB", str(source.with_suffix(""))),
                      patch.object(mirror_repo, "GITEE", str(target.with_suffix(""))),
                      patch.object(mirror_repo, "PUBLIC_KEY", public),
                      patch.object(mirror_repo, "check_public", side_effect=route_check_public),
                      patch.object(mirror_release, "GITEE", f"{base_url}/gitee-api"),
                      patch.object(mirror_release, "MIRROR", f"{base_url}/gitee-dl"),
                      patch.object(mirror_release, "RANGE_THRESHOLD", 32 * 1024),
                      patch.object(mirror_release, "RANGE_CHUNK", 32 * 1024),
                      patch.object(mirror_release, "pages", side_effect=route_pages),
                      patch.object(mirror_release.PUBLIC, "open", side_effect=route_public),
                      patch.object(mirror_release, "upload", side_effect=AssertionError("GitHub runner must not upload")),
                      patch.dict("os.environ", {"GITEE_TOKEN": "fixture", "GITHUB_RUN_ID": "99"})):
                    res1 = trigger.prepare_and_push(
                        tag=plugin_tag,
                        poll_interval=0.05,
                        wait_timeout=15.0,
                        summary_out=str(summary_file),
                    )
                    self.assertEqual(sorted(res1["pendingTags"]), sorted([hub_tag, plugin_tag]))
                    self.assertIsNotNone(res1["commit"])

                    catalog_head = mirror_repo.git(target, "rev-parse", "catalog")
                    stable_head = mirror_repo.git(target, "rev-parse", "hub-stable")
                    main_head = mirror_repo.git(target, "rev-parse", "main")
                    readme = mirror_repo.git(target, "show", "main:README.md").decode("utf-8")
                    self.assertIn(f"{target.with_suffix('')}/releases/tag/{hub_tag}", readme)
                    self.assertEqual(
                        mirror_repo.git(target, "rev-parse", "catalog^{tree}"),
                        mirror_repo.git(source, "rev-parse", "catalog^{tree}"),
                    )
                    self.assertEqual(
                        mirror_repo.git(target, "rev-parse", "hub-stable^{tree}"),
                        mirror_repo.git(source, "rev-parse", "hub-stable^{tree}"),
                    )

                    # Second run detects all attachments already present and skips Gitee Go trigger entirely.
                    res2 = trigger.prepare_and_push(
                        tag=plugin_tag,
                        poll_interval=0.05,
                        wait_timeout=5.0,
                        summary_out=str(summary_file),
                    )
                    self.assertEqual(res2["pendingTags"], [])
                    self.assertIsNone(res2["commit"])
                    self.assertEqual(mirror_repo.git(target, "rev-parse", "catalog"), catalog_head)
                    self.assertEqual(mirror_repo.git(target, "rev-parse", "hub-stable"), stable_head)
                    self.assertEqual(mirror_repo.git(target, "rev-parse", "main"), main_head)

                worker.join(timeout=2)
                self.assertEqual(worker_error, [])
                summary_text = summary_file.read_text(encoding="utf-8")
                self.assertIn(res1["requestId"], summary_text)
                self.assertIn("gitee-go-hybrid", summary_text)
            finally:
                stop_worker.set()
                server.shutdown()
                server.server_close()

    def test_webhook_validation_requires_https_without_credentials(self):
        with self.assertRaises(ValueError):
            trigger._notify_webhook("http://example.test/hook", {"ok": True})
        with self.assertRaises(ValueError):
            trigger._notify_webhook("https://user:pass@example.test/hook", {"ok": True})

        class FakeResp:
            status = 202

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        with patch.object(mirror_release.API, "open", return_value=FakeResp()) as opened:
            trigger._notify_webhook("https://hook.example.test/trigger", {"requestId": "req-1"})
            req = opened.call_args.args[0]
            self.assertEqual(req.full_url, "https://hook.example.test/trigger")
            self.assertEqual(json.loads(req.data.decode("utf-8")), {"requestId": "req-1"})


if __name__ == "__main__":
    unittest.main()

"""End-to-end tests for GitHub mirror-sync trigger publishing and Gitee Go pull execution."""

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
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from hub import stable_release
from hub.signing import ensure_signing_key, sign_detached
from scripts import gitee_go_sync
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
    def test_prepare_trigger_bundle_and_gitee_go_sync_end_to_end(self):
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
            (source / "secret.pem").write_bytes(b"-----BEGIN " + b"EC PRIVATE KEY-----\nSECRET\n")
            (source / "hub").mkdir()
            (source / "hub" / "app.py").write_text("print('not-for-mirror')\n", encoding="utf-8")
            mirror_repo.git(source, "add", ".")
            mirror_repo.git(source, "commit", "-qm", "Main source")

            private, public = base / "release.key", base / "release.pub"
            ensure_signing_key(private, public, create=True)

            plugin_tag = "plugin-demo-v1.2.0"
            plugin_name = "demo-1.2.0.mihub"
            plugin_bytes = b"".join(bytes([(i * 23) % 253]) * 1024 for i in range(96))  # 96 KiB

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

            gitee_state = {"releases": {}, "attachments": {}, "next_rid": 100, "next_aid": 500, "webhooks": [], "lock": threading.Lock()}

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
                            rows = [
                                {k: v for k, v in rel.items() if k != "_bytes"}
                                for rel in gitee_state["releases"].values()
                            ]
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
                    if parsed.path == "/webhook":
                        gitee_state["webhooks"].append(json.loads(body.decode("utf-8")))
                        self._send_json(200, {"ok": True})
                        return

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

                    att_m = re.fullmatch(r"/gitee-api/releases/(\d+)/attach_files", parsed.path)
                    if att_m:
                        rid = int(att_m.group(1))
                        ctype = self.headers.get("Content-Type", "")
                        boundary = ctype.split("boundary=", 1)[1].encode("ascii")
                        parts = body.split(b"--" + boundary)
                        file_name = None
                        file_bytes = None
                        for part in parts:
                            if b'name="file"' in part:
                                header, rest = part.split(b"\r\n\r\n", 1)
                                file_bytes = rest[:-2] if rest.endswith(b"\r\n") else rest
                                m = re.search(rb'filename="([^"]+)"', header)
                                file_name = m.group(1).decode("utf-8")
                        with gitee_state["lock"]:
                            rel = next(r for r in gitee_state["releases"].values() if r["id"] == rid)
                            aid = gitee_state["next_aid"]
                            gitee_state["next_aid"] += 1
                            att = {
                                "id": aid,
                                "name": file_name,
                                "size": len(file_bytes),
                                "browser_download_url": f"{mirror_release.MIRROR}/releases/download/{rel['tag_name']}/{file_name}",
                                "_bytes": file_bytes,
                            }
                            gitee_state["attachments"][rid][file_name] = att
                        self._send_json(201, {k: v for k, v in att.items() if k != "_bytes"})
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
            try:
                with (patch.object(mirror_repo, "GITHUB", str(source.with_suffix(""))),
                      patch.object(mirror_repo, "GITEE", str(target.with_suffix(""))),
                      patch.object(mirror_repo, "PUBLIC_KEY", public),
                      patch.object(mirror_release, "pages", return_value=github_releases),
                      patch.dict("os.environ", {"GITEE_TOKEN": "fixture", "GITHUB_RUN_ID": "42"})):
                    first = trigger.prepare_and_push(
                        tag=plugin_tag,
                        summary_out=str(summary_file),
                    )
                    second = trigger.prepare_and_push(
                        tag=plugin_tag,
                        summary_out=str(summary_file),
                    )
                self.assertNotEqual(first["commit"], second["commit"])
                self.assertNotEqual(first["requestId"], second["requestId"])
                summary_text = summary_file.read_text(encoding="utf-8")
                self.assertIn(first["requestId"], summary_text)
                self.assertIn("gitee_go", summary_text)

                files = {
                    line.decode("utf-8")
                    for line in mirror_repo.git(target, "ls-tree", "-r", "--name-only", "mirror-sync").splitlines()
                }
                self.assertIn(".workflow/mirror-sync.yml", files)
                self.assertIn(".github/release-signing.pub", files)
                self.assertIn("hub/__init__.py", files)
                self.assertIn("hub/VERSION", files)
                self.assertIn("scripts/__init__.py", files)
                self.assertIn("scripts/gitee_go_sync.py", files)
                self.assertIn("sync-payload/sync-request.json", files)
                self.assertNotIn("secret.pem", files)
                self.assertNotIn("hub/app.py", files)

                workflow_text = mirror_repo.git(target, "show", "mirror-sync:.workflow/mirror-sync.yml").decode("utf-8")
                self.assertIn("precise:\n        - mirror-sync", workflow_text)
                self.assertNotIn("- main", workflow_text)
                self.assertNotIn("- catalog", workflow_text)
                self.assertNotIn("- hub-stable", workflow_text)
                self.assertIn("python3 -u scripts/gitee_go_sync.py", workflow_text)

                for py_rel in sorted(f for f in files if f.endswith(".py")):
                    src = mirror_repo.git(target, "show", f"mirror-sync:{py_rel}").decode("utf-8")
                    _check_python_39_ast(src, py_rel)

                # Extract mirror-sync into an isolated directory and prove imports work without the main repo.
                mirror_repo.git(base, "clone", "--quiet", "--branch", "mirror-sync", str(target), str(checkout))
                env_isolated = {
                    "PATH": os.environ.get("PATH", ""),
                    "PYTHONPATH": str(checkout),
                }
                subprocess.run(
                    [sys.executable, "-I", "-c",
                     "import sys; sys.path.insert(0, sys.argv[1]); "
                     "import hub.manifest, hub.stable_release, hub.signing, scripts.gitee_go_sync",
                     str(checkout)],
                    cwd=checkout,
                    env=env_isolated,
                    check=True,
                )

                # Route GitHub public asset downloads to our local Range mock server
                # while keeping canonical https://github.com/... asset URLs intact.
                orig_urlopen = mirror_release.PUBLIC.open

                def route_github_or_gitee(req, *args, **kwargs):
                    url = req.full_url if hasattr(req, "full_url") else str(req)
                    if url.startswith(f"https://github.com/{mirror_release.PROJECT}/releases/download/"):
                        rewritten = base_url + "/github/" + mirror_release.PROJECT + url.split(mirror_release.PROJECT, 1)[1]
                        headers = dict(req.header_items())
                        req = mirror_release.Request(rewritten, headers=headers)
                    elif url.startswith(f"{base_url}/gitee-dl/"):
                        pass
                    return orig_urlopen(req, *args, **kwargs)

                def route_check_public(url, asset, output=None):
                    prefix = str(target.with_suffix("")) + "/releases/download/"
                    if url.startswith(prefix):
                        url = f"{base_url}/gitee-dl/releases/download/" + url[len(prefix):]
                    return mirror_release.check_public(url, asset, output)

                with (patch.dict("os.environ", {"XMHUB_MIRROR_TOKEN": "gitee-go-tok"}, clear=True),
                      patch.object(mirror_release, "GITEE", f"{base_url}/gitee-api"),
                      patch.object(mirror_release, "MIRROR", f"{base_url}/gitee-dl"),
                      patch.object(mirror_release, "RANGE_THRESHOLD", 32 * 1024),
                      patch.object(mirror_release, "RANGE_CHUNK", 32 * 1024),
                      patch.object(mirror_release.PUBLIC, "open", side_effect=route_github_or_gitee),
                      patch.object(mirror_repo, "check_public", side_effect=route_check_public),
                      patch.object(mirror_repo, "GITHUB", str(base / "unreachable-github")),
                      patch.object(mirror_repo, "GITEE", str(target.with_suffix(""))),
                      patch.object(mirror_repo, "PUBLIC_KEY", public)):
                    gitee_go_sync.run_sync(checkout / "sync-payload")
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

                    # Re-running the same sync is idempotent and skips re-upload.
                    with patch.object(mirror_release, "upload", side_effect=AssertionError("Should not re-upload")):
                        gitee_go_sync.run_sync(checkout / "sync-payload")
                    self.assertEqual(mirror_repo.git(target, "rev-parse", "catalog"), catalog_head)
                    self.assertEqual(mirror_repo.git(target, "rev-parse", "hub-stable"), stable_head)
                    self.assertEqual(mirror_repo.git(target, "rev-parse", "main"), main_head)
            finally:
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

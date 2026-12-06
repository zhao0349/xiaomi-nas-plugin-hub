"""Tests for zero-token verification, batched sync, and mirror fallback of Gitee release assets."""

import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from scripts import mirror_gitee_release as mirror


class MirrorReleaseTests(unittest.TestCase):
    def setUp(self):
        self.tag = "plugin-demo-v1.0.0"
        self.name = "demo-1.0.0.mihub"
        self.path = f"/releases/download/{self.tag}/{self.name}"
        self.data = b"signed plugin envelope"
        self.asset = {
            "name": self.name, "size": len(self.data),
            "digest": "sha256:" + hashlib.sha256(self.data).hexdigest(), "state": "uploaded",
            "browser_download_url": f"https://github.com/{mirror.PROJECT}{self.path}",
        }
        self.source = {"tag_name": self.tag, "name": "Demo", "body": "Notes", "prerelease": True,
                       "assets": [self.asset]}
        self.dest = {"id": 50, "name": self.name, "size": len(self.data),
                     "browser_download_url": mirror.MIRROR + self.path}
        self.release = {"id": 3, "tag_name": self.tag, "name": "Demo", "body": "Notes", "prerelease": True}

    def test_read_only_verifies_original_release_without_receipt(self):
        with patch.object(mirror, "gitee_release", return_value=self.release), \
                patch.object(mirror, "gitee_attachments", return_value={self.name: self.dest}), \
                patch.object(mirror, "check_public") as read, patch.object(mirror, "release_form") as publish:
            mirror.sync_release(self.source)
            read.assert_called_once_with(self.dest["browser_download_url"], self.asset)
            publish.assert_not_called()

    def test_optional_github_token_is_scoped_to_github_metadata(self):
        with patch.dict(os.environ, {"GH_TOKEN": "metadata-only"}), \
                patch.object(mirror.API, "open", side_effect=lambda *a, **kw: io.BytesIO(b"{}")) as get_json, \
                patch.object(mirror.PUBLIC, "open", side_effect=lambda *a, **kw: io.BytesIO(self.data)) as public:
            mirror.read_json(mirror.GITHUB + "/releases")
            self.assertEqual(get_json.call_args.args[0].get_header("Authorization"), "Bearer metadata-only")
            mirror.read_json(mirror.GITEE + "/releases")
            self.assertFalse(get_json.call_args.args[0].has_header("Authorization"))
            for url in (self.asset["browser_download_url"], self.dest["browser_download_url"]):
                mirror.check_public(url, self.asset)
                self.assertFalse(public.call_args.args[0].has_header("Authorization"))

    def test_gitee_token_is_scoped_to_gitee_get_and_supports_xmhub_mirror_token(self):
        with patch.dict(os.environ, {"GH_TOKEN": "gh-secret", "XMHUB_MIRROR_TOKEN": "gitee-secret"}, clear=True):
            self.assertEqual(mirror.resolve_gitee_token(), "gitee-secret")
            with patch.object(mirror.API, "open", side_effect=lambda *a, **kw: io.BytesIO(b"{}")) as api_open:
                mirror.read_json(mirror.GITEE + "/releases", gitee_token="gitee-secret")
                self.assertEqual(api_open.call_args.args[0].get_header("Authorization"), "Bearer gitee-secret")
                mirror.read_json(mirror.GITHUB + "/releases", gitee_token="gitee-secret")
                self.assertEqual(api_open.call_args.args[0].get_header("Authorization"), "Bearer gh-secret")
                mirror.read_json(mirror.GITEE + "/releases", method="POST", data=b"{}", gitee_token="gitee-secret")
                self.assertFalse(api_open.call_args.args[0].has_header("Authorization"))

    def test_publish_once_then_skip_bytes_until_attachment_changes(self):
        with patch.object(mirror, "gitee_release", return_value=self.release), \
                patch.object(mirror, "gitee_attachments", return_value={}) as attachments, \
                patch.object(mirror, "check_public") as read, \
                patch.object(mirror, "upload", return_value=self.dest) as upload, \
                patch.object(mirror, "release_form") as publish:
            mirror.sync_release(self.source, token="example")
            self.assertEqual([c.args[0] for c in read.call_args_list],
                             [self.asset["browser_download_url"], self.dest["browser_download_url"]])
            upload.assert_called_once()
            self.release["body"] = publish.call_args.args[1]
            attachments.return_value = {self.name: self.dest}
            read.reset_mock()
            publish.reset_mock()
            mirror.sync_release(self.source, token="example")
            read.assert_not_called()
            publish.assert_not_called()

            mirror.sync_release(self.source, token=None)
            read.assert_called_once_with(self.dest["browser_download_url"], self.asset)
            publish.assert_not_called()
            self.dest["id"] += 1
            read.side_effect = mirror.MirrorError("different digest")
            with self.assertRaises(mirror.MirrorError):
                mirror.sync_release(self.source, token="example")
            upload.assert_called_once()
            publish.assert_not_called()

    def test_sync_from_manifest_batches_gitee_releases_without_github_api_calls(self):
        tag_a, tag_b = "plugin-a-v1.0.0", "plugin-b-v2.0.0"
        data_a, data_b = b"payload-a", b"payload-b"
        rel_a = {
            "tag_name": tag_a, "name": "A", "body": "Notes A", "prerelease": False,
            "assets": [{"name": "a-1.0.0.mihub", "size": len(data_a),
                        "digest": "sha256:" + hashlib.sha256(data_a).hexdigest(), "state": "uploaded",
                        "browser_download_url": f"https://github.com/{mirror.PROJECT}/releases/download/{tag_a}/a-1.0.0.mihub"}],
        }
        rel_b = {
            "tag_name": tag_b, "name": "B", "body": "Notes B", "prerelease": False,
            "assets": [{"name": "b-2.0.0.mihub", "size": len(data_b),
                        "digest": "sha256:" + hashlib.sha256(data_b).hexdigest(), "state": "uploaded",
                        "browser_download_url": f"https://github.com/{mirror.PROJECT}/releases/download/{tag_b}/b-2.0.0.mihub"}],
        }
        dest_a = {"id": 101, "name": "a-1.0.0.mihub", "size": len(data_a),
                  "browser_download_url": mirror.MIRROR + f"/releases/download/{tag_a}/a-1.0.0.mihub"}
        dest_b = {"id": 102, "name": "b-2.0.0.mihub", "size": len(data_b),
                  "browser_download_url": mirror.MIRROR + f"/releases/download/{tag_b}/b-2.0.0.mihub"}
        stamp_a = mirror.receipt(tag_a, 11, {rel_a["assets"][0]["name"]: rel_a["assets"][0]}, {dest_a["name"]: dest_a})
        stamp_b = mirror.receipt(tag_b, 12, {rel_b["assets"][0]["name"]: rel_b["assets"][0]}, {dest_b["name"]: dest_b})
        gitee_list = [
            {"id": 11, "tag_name": tag_a, "name": "A", "body": f"Notes A\n\n{stamp_a}", "prerelease": False},
            {"id": 12, "tag_name": tag_b, "name": "B", "body": f"Notes B\n\n{stamp_b}", "prerelease": False},
        ]
        manifest = {"schemaVersion": 1, "repository": mirror.PROJECT, "requestId": "req-1", "releases": [rel_a, rel_b]}
        with tempfile.TemporaryDirectory() as tmp:
            manifest_path = Path(tmp) / "sync-request.json"
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

            def fake_read_json(url, *, method="GET", data=None, headers=None, missing_ok=False,
                               gitee_token=None, retries=3, timeout=180):
                self.assertFalse(url.startswith(mirror.GITHUB), f"Unexpected GitHub API call: {url}")
                self.assertEqual(gitee_token, "gitee-tok")
                if url.startswith(f"{mirror.GITEE}/releases?"):
                    return gitee_list
                if url.startswith(f"{mirror.GITEE}/releases/11/attach_files"):
                    return [dest_a]
                if url.startswith(f"{mirror.GITEE}/releases/12/attach_files"):
                    return [dest_b]
                raise AssertionError(f"Unexpected URL: {url}")

            with patch.object(mirror, "read_json", side_effect=fake_read_json) as rj, \
                    patch.object(mirror, "check_public") as cp:
                verified = mirror.sync_from_manifest(manifest_path, token="gitee-tok")
                self.assertEqual(verified, {tag_a: {"a-1.0.0.mihub": len(data_a)}, tag_b: {"b-2.0.0.mihub": len(data_b)}})
                self.assertEqual(rj.call_count, 3)
                cp.assert_not_called()

    def test_configured_github_mirrors_validation(self):
        with patch.dict(os.environ, {"XMHUB_GITHUB_MIRRORS": "https://m1.example/gh, https://m2.example/"}):
            self.assertEqual(mirror.configured_github_mirrors(), ["https://m1.example/gh", "https://m2.example"])
        for bad in ("http://insecure.example", "https://user:pass@m.example", "https://m.example/?q=1"):
            with patch.dict(os.environ, {"XMHUB_GITHUB_MIRRORS": bad}):
                with self.assertRaises(mirror.MirrorError):
                    mirror.configured_github_mirrors()

    def test_download_source_asset_range_resume_and_mirror_tamper_fallback(self):
        payload = b"".join(bytes([(i * 17) % 251]) * 1024 for i in range(160))  # 160 KiB
        asset = {
            "name": "large-plugin.mihub",
            "size": len(payload),
            "digest": "sha256:" + hashlib.sha256(payload).hexdigest(),
        }
        state = {"range_requests": 0, "resume_requests": 0, "drop_first_single": True, "lock": threading.Lock()}

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_GET(self):
                rng = self.headers.get("Range")
                if self.path == "/range/pkg":
                    with state["lock"]:
                        state["range_requests"] += 1
                    if rng and rng.startswith("bytes="):
                        start_s, end_s = rng[6:].split("-", 1)
                        start = int(start_s)
                        end = int(end_s) if end_s else len(payload) - 1
                        chunk = payload[start:end + 1]
                        self.send_response(206)
                        self.send_header("Content-Range", f"bytes {start}-{end}/{len(payload)}")
                        self.send_header("Content-Length", str(len(chunk)))
                        self.end_headers()
                        self.wfile.write(chunk)
                        return
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return

                if self.path == "/resume/pkg":
                    with state["lock"]:
                        state["resume_requests"] += 1
                        drop_now = state["drop_first_single"]
                        if drop_now:
                            state["drop_first_single"] = False
                    if drop_now:
                        half = len(payload) // 2
                        self.send_response(200)
                        self.send_header("Content-Length", str(len(payload)))
                        self.end_headers()
                        self.wfile.write(payload[:half])
                        self.wfile.flush()
                        return
                    if rng and rng.startswith("bytes="):
                        start = int(rng[6:].rstrip("-"))
                        tail = payload[start:]
                        self.send_response(206)
                        self.send_header("Content-Range", f"bytes {start}-{len(payload) - 1}/{len(payload)}")
                        self.send_header("Content-Length", str(len(tail)))
                        self.end_headers()
                        self.wfile.write(tail)
                        return
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return

                if self.path.startswith("/direct-fail"):
                    self.send_response(503)
                    self.end_headers()
                    return

                if self.path.startswith("/bad-mirror/"):
                    tampered = b"X" * len(payload)
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(tampered)))
                    self.end_headers()
                    self.wfile.write(tampered)
                    return

                if self.path.startswith("/good-mirror/"):
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return

                self.send_response(404)
                self.end_headers()

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"
        try:
            with tempfile.TemporaryDirectory() as tmp:
                out_range = Path(tmp) / "range.mihub"
                mirror.download_source_asset(
                    f"{base}/range/pkg", asset, out_range,
                    range_threshold=32 * 1024, chunk_size=40 * 1024, workers=4,
                )
                self.assertEqual(out_range.read_bytes(), payload)
                self.assertGreaterEqual(state["range_requests"], 5)  # 1 probe + 4 chunks

                out_resume = Path(tmp) / "resume.mihub"
                mirror.download_source_asset(
                    f"{base}/resume/pkg", asset, out_resume,
                    range_threshold=10 * 1024 * 1024,
                )
                self.assertEqual(out_resume.read_bytes(), payload)
                self.assertEqual(state["resume_requests"], 2)

                out_fallback = Path(tmp) / "fallback.mihub"
                with patch.object(mirror, "configured_github_mirrors",
                                  return_value=[f"{base}/bad-mirror", f"{base}/good-mirror"]):
                    mirror.download_source_asset(
                        f"{base}/direct-fail", asset, out_fallback,
                        range_threshold=32 * 1024, chunk_size=64 * 1024, workers=2,
                    )
                self.assertEqual(out_fallback.read_bytes(), payload)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()

"""Tests for lightweight GitHub -> CNB Cloud Native Build trigger and status polling."""

from __future__ import annotations

import json
import tempfile
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from scripts import cnb_mirror_sync as sync
from scripts import trigger_cnb_mirror as trigger
from tests._helpers import start_test_server


class TriggerCnbMirrorTest(unittest.TestCase):
    def test_trigger_mirror_encodes_manifest_starts_build_and_polls_until_success(self):
        captured_start: list[tuple[str, dict]] = []
        statuses = ["pending", "running", "success"]

        class CnbApi(BaseHTTPRequestHandler):
            def _send(self, code: int, data: dict) -> None:
                body = json.dumps(data).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                if self.headers.get("Authorization") != "Bearer trigger-tok":
                    self._send(401, {"error": "unauthorized"})
                    return
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                payload = json.loads(raw.decode("utf-8"))
                captured_start.append((self.path, payload))
                self._send(
                    200,
                    {
                        "success": True,
                        "sn": "cnb-sn-42",
                        "buildLogUrl": "https://cnb.cool/zhao0349/xiaomi-nas-plugin-hub/-/build/logs/cnb-sn-42",
                    },
                )

            def do_GET(self):
                if self.headers.get("Authorization") != "Bearer trigger-tok":
                    self._send(401, {"error": "unauthorized"})
                    return
                if not statuses:
                    self._send(500, {"error": "unexpected extra poll"})
                    return
                state = statuses.pop(0)
                if state == "transient":
                    self._send(502, {"error": "bad gateway"})
                    return
                self._send(200, {"status": state})

            def log_message(self, *_):
                pass

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), CnbApi)
        start_test_server(httpd)
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        api_base = f"http://127.0.0.1:{httpd.server_port}"

        sample_releases = [
            {
                "tag_name": "v1.3.4",
                "name": "Hub 1.3.4",
                "draft": False,
                "prerelease": False,
                "published_at": "2026-06-01T00:00:00Z",
                "assets": [
                    {
                        "name": "xmhub-bootstrap.tar.gz",
                        "size": 1234,
                        "state": "uploaded",
                        "digest": "sha256:" + "a" * 64,
                        "browser_download_url": "https://github.com/zhao0349/xiaomi-nas-plugin-hub/releases/download/v1.3.4/xmhub-bootstrap.tar.gz",
                    }
                ],
            }
        ]

        real_http_json = trigger._http_json

        def routed_http_json(url: str, **kwargs):
            if url.startswith("https://api.github.com/"):
                return sample_releases
            return real_http_json(url, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            summary_file = Path(tmp) / "summary.md"
            with mock.patch.object(trigger, "_http_json", side_effect=routed_http_json):
                result = trigger.trigger_mirror(
                    tag="v1.3.4",
                    wait=True,
                    poll_interval=0.01,
                    wait_timeout=5.0,
                    summary_out=str(summary_file),
                    api_base=api_base,
                    token="trigger-tok",
                )
            self.assertEqual(result["sn"], "cnb-sn-42")
            self.assertEqual(result["status"], "success")
            self.assertEqual(len(captured_start), 1)
            path, body = captured_start[0]
            self.assertEqual(path, f"/{trigger.PROJECT_SLUG}/-/build/start")
            self.assertEqual(body["event"], "api_trigger_mirror")
            self.assertEqual(body["branch"], "main")
            self.assertEqual(body["sync"], "false")
            self.assertEqual(body["env"]["TARGET_TAG"], "v1.3.4")
            decoded = sync.decode_sync_manifest_gz(body["env"]["SYNC_MANIFEST_GZ"])
            self.assertEqual(decoded["releases"][0]["tag_name"], "v1.3.4")
            summary_text = summary_file.read_text(encoding="utf-8")
            self.assertIn("cnb-sn-42", summary_text)
            self.assertIn("cnb.cool", summary_text)

            # Failure status must raise TriggerError with build log URL.
            statuses[:] = ["transient", "error"]
            with mock.patch.object(trigger, "_http_json", side_effect=routed_http_json):
                with self.assertRaisesRegex(trigger.TriggerError, "cnb-sn-42"):
                    trigger.trigger_mirror(
                        wait=True,
                        poll_interval=0.01,
                        wait_timeout=5.0,
                        api_base=api_base,
                        token="trigger-tok",
                    )

            # --check mode performs zero CNB API calls.
            calls_before = len(captured_start)
            with mock.patch.object(trigger, "_http_json", side_effect=routed_http_json):
                check_res = trigger.trigger_mirror(check=True, summary_out=str(summary_file), api_base=api_base)
            self.assertEqual(len(captured_start), calls_before)
            self.assertEqual(check_res["releaseCount"], 1)

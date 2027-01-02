"""HTTP, CLI legacy, and concurrent ZIP streaming tests for Diagnostics v2."""

from __future__ import annotations

from contextlib import contextmanager
import errno
import http.client
import io
import json
import os
from pathlib import Path
import re
import tempfile
import threading
import unittest
import urllib.request
from unittest.mock import patch
import zipfile

from hub import cli
from hub import diagnostics_v2 as d
from hub import server as hub_server
from hub.installer import HubInstaller
from hub.server import HubWebServer
from tests._helpers import build_sample_catalog, json_request, start_test_server
from tests.helpers.hub_core_fixtures import (
    prepare_deployed_nas_fixture,
    start_authenticated_hub_server,
)


class DiagnosticsV2HttpTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_lan_http_zip_and_cli_legacy(self) -> None:
        catalog, pub, _ = build_sample_catalog(self.root / "repo", plugin_id="dockerctl")
        installer = HubInstaller(catalog, pub, root=self.root, user_id="u10001", execute_system=False)
        installer.install("dockerctl")
        fixture = self.root / "api"
        api_installer = prepare_deployed_nas_fixture(fixture, self.root / "deploy-repo")
        with start_authenticated_hub_server(api_installer, password="test-password-for-diag-api") as hub:
            opener = hub.opener.open
            headers = hub.headers
            base = hub.base_url
            status, response, _ = json_request(
                opener, base + "/api/diagnostics?scope=plugins&pluginIds=dockerctl", headers=headers
            )
            self.assertEqual(status, 200, response)
            self.assertEqual(response["diagnostics"]["scope"]["pluginIds"], ["dockerctl"])
            status, response, _ = json_request(
                opener,
                base + "/api/diagnostics/prepare-download",
                {"scope": "plugins", "pluginIds": ["dockerctl"]},
                headers=headers,
            )
            self.assertEqual(status, 200, response)

            real_build_zip = d.build_zip
            real_fstat = os.fstat
            unlinked_fds: set[int] = set()

            @contextmanager
            def tracking_build_zip(*args, **kwargs):
                with real_build_zip(*args, **kwargs) as archive:
                    unlinked_fds.add(archive.fileno())
                    yield archive

            def fuse_cfs_fstat(fd, *args, **kwargs):
                if fd in unlinked_fds:
                    raise FileNotFoundError(errno.ENOENT, "No such file or directory")
                return real_fstat(fd, *args, **kwargs)

            with patch("hub.diagnostics_v2.build_zip", tracking_build_zip), patch("os.fstat", fuse_cfs_fstat):
                with opener(
                    urllib.request.Request(base + "/" + response["browserDownloadUrl"], headers=headers),
                    timeout=10,
                ) as dl:
                    self.assertEqual(dl.headers["Content-Type"], "application/zip")
                    with zipfile.ZipFile(io.BytesIO(dl.read())) as archive:
                        parsed = json.loads(archive.read("diagnostics.json"))
                        self.assertEqual(parsed["scope"]["pluginIds"], ["dockerctl"])
                        self.assertEqual(parsed["options"]["temporaryStorage"], "data_pool")
            self.assertTrue(unlinked_fds)
        staging = fixture / "nas/pool0/.xiaomi-plugin-hub-staging/u10001/diagnostics"
        self.assertTrue(staging.is_dir())
        self.assertEqual(list(staging.iterdir()), [])
        self.assertFalse(any((fixture / "nas/pool0/u10001/data").glob(".diagnostics-*")))
        for flags, filename in (
            (["--scope", "plugins", "--plugin-ids", "dockerctl"], "logs.zip"),
            (["--plugin-id", "dockerctl"], "legacy.json"),
        ):
            self.assertEqual(
                cli.main(
                    ["--root", str(fixture), "--user-id", "u10001", "--no-system", "diagnostics", *flags, "--output", str(fixture / filename)]
                ),
                0,
            )
            self.assertTrue((fixture / filename).is_file())

    def test_concurrent_preview_succeeds_during_zip_send_and_pool_stage(self) -> None:
        fixture = self.root / "concurrent-api"
        api_installer = prepare_deployed_nas_fixture(fixture, self.root / "concurrent-repo")

        # 1) Block inside _send_bytes during LAN ZIP download and verify concurrent preview returns 200.
        with start_authenticated_hub_server(api_installer, password="test-password-for-diag-api") as lan:
            opener = lan.opener.open
            lan_base = lan.base_url
            lan_headers = lan.headers

            send_entered = threading.Event()
            send_release = threading.Event()
            real_send_bytes = hub_server.HubRequestHandler._send_bytes

            def blocking_send_bytes(handler, status_code, payload, content_type, *args, **kwargs):
                if content_type == "application/zip":
                    send_entered.set()
                    self.assertTrue(send_release.wait(5), "timed out waiting to release _send_bytes")
                return real_send_bytes(handler, status_code, payload, content_type, *args, **kwargs)

            dl_result: dict = {}

            def run_download():
                try:
                    req = urllib.request.Request(
                        lan_base + "/api/diagnostics/download?scope=plugins&pluginIds=dockerctl",
                        headers=lan_headers,
                    )
                    with opener(req, timeout=10) as resp:
                        dl_result["status"] = resp.status
                        dl_result["body"] = resp.read()
                except Exception as exc:  # pragma: no cover - surfaced by assertion below
                    dl_result["error"] = exc

            with patch.object(hub_server.HubRequestHandler, "_send_bytes", blocking_send_bytes):
                worker = threading.Thread(target=run_download)
                worker.start()
                try:
                    self.assertTrue(send_entered.wait(5), "_send_bytes was not entered")
                    preview_status, preview_body, _ = json_request(
                        opener, lan_base + "/api/diagnostics?scope=plugins&pluginIds=dockerctl", headers=lan_headers
                    )
                    self.assertEqual(preview_status, 200, preview_body)
                    self.assertEqual(preview_body["diagnostics"]["scope"]["pluginIds"], ["dockerctl"])
                finally:
                    send_release.set()
                    worker.join(timeout=10)
            self.assertNotIn("error", dl_result)
            self.assertEqual(dl_result.get("status"), 200)
            with zipfile.ZipFile(io.BytesIO(dl_result["body"])) as archive:
                self.assertEqual(json.loads(archive.read("diagnostics.json"))["scope"]["pluginIds"], ["dockerctl"])

        # 2) Block inside stage_export_file during proxy prepare-download and verify concurrent preview returns 200.
        proxy_pool_mount = self.root / "concurrent-proxy-pool0"
        (proxy_pool_mount / "u10001/data").mkdir(parents=True)
        proxy_srv = HubWebServer(
            ("127.0.0.1", 0),
            installer=api_installer,
            trusted_proxy=True,
            cgi_proxy_token="proxy-secret-token-concurrent",
            pool_mount=proxy_pool_mount,
        )
        start_test_server(proxy_srv)
        self.addCleanup(proxy_srv.server_close)
        self.addCleanup(proxy_srv.shutdown)
        proxy_addr = proxy_srv.server_address
        proxy_hdrs = {
            "X-Xiaomi-Proxy-Token": "proxy-secret-token-concurrent",
            "X-Xiaomi-Authenticated-User": "u10001",
        }
        conn = http.client.HTTPConnection(*proxy_addr, timeout=5)
        try:
            conn.request("GET", "/", headers=proxy_hdrs)
            html = conn.getresponse().read()
        finally:
            conn.close()
        sess_tok = re.search(rb'name="session-token" content="([^"]+)', html)[1].decode()  # type: ignore[index]
        csrf_tok = re.search(rb'name="csrf-token" content="([^"]+)', html)[1].decode()  # type: ignore[index]
        authed = {**proxy_hdrs, "X-Hub-Session": sess_tok, "X-CSRF-Token": csrf_tok}

        stage_entered = threading.Event()
        stage_release = threading.Event()
        real_stage_export_file = hub_server.stage_export_file

        def blocking_stage_export_file(*args, **kwargs):
            stage_entered.set()
            self.assertTrue(stage_release.wait(5), "timed out waiting to release stage_export_file")
            return real_stage_export_file(*args, **kwargs)

        stage_result: dict = {}

        def run_prepare():
            c = http.client.HTTPConnection(*proxy_addr, timeout=10)
            try:
                body = json.dumps({"scope": "plugins", "pluginIds": ["dockerctl"]}).encode("utf-8")
                c.request(
                    "POST",
                    "/api/diagnostics/prepare-download",
                    body=body,
                    headers={**authed, "Content-Type": "application/json", "Content-Length": str(len(body))},
                )
                resp = c.getresponse()
                stage_result["status"] = resp.status
                stage_result["body"] = json.loads(resp.read())
            except Exception as exc:  # pragma: no cover - surfaced by assertion below
                stage_result["error"] = exc
            finally:
                c.close()

        with patch.object(hub_server, "stage_export_file", blocking_stage_export_file):
            worker = threading.Thread(target=run_prepare)
            worker.start()
            try:
                self.assertTrue(stage_entered.wait(5), "stage_export_file was not entered")
                c2 = http.client.HTTPConnection(*proxy_addr, timeout=5)
                try:
                    c2.request("GET", "/api/diagnostics?scope=plugins&pluginIds=dockerctl", headers=authed)
                    resp2 = c2.getresponse()
                    preview_body2 = json.loads(resp2.read())
                    self.assertEqual(resp2.status, 200, preview_body2)
                    self.assertEqual(preview_body2["diagnostics"]["scope"]["pluginIds"], ["dockerctl"])
                finally:
                    c2.close()
            finally:
                stage_release.set()
                worker.join(timeout=10)
        self.assertNotIn("error", stage_result)
        self.assertEqual(stage_result.get("status"), 200, stage_result.get("body"))
        self.assertTrue(stage_result["body"]["ok"])


if __name__ == "__main__":
    unittest.main()

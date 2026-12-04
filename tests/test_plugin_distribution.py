"""Installed-market HTTP flows with signed release assets and a real streaming connection."""

import io
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from hub.distribution import RAW_CATALOG
from hub.installer import HubInstaller
from hub.server import HubWebServer
from hub.updater import _asset_url
from tests._helpers import full_catalog_fixture, json_request, start_test_server


class MarketInstallTest(unittest.TestCase):
    def setUp(self):
        catalog, key, _ = full_catalog_fixture()
        self.pkg = next(p for p in json.loads((catalog / "catalog.json").read_bytes())["packages"]
                        if p["id"] == "devicemanager")
        self.asset = (catalog / "bundles" / self.pkg["assetName"]).read_bytes()
        self.stall = False
        self.resume = threading.Event()
        self.downloads = 0
        release_url = _asset_url(self.pkg["releaseTag"], self.pkg["assetName"])
        urls = {f"{RAW_CATALOG}/{name}": (catalog / name).read_bytes()
                for name in ("catalog.json", "catalog.json.sig", self.pkg["icon"])}
        urls[release_url] = self.asset
        fixture = self

        class Release(BaseHTTPRequestHandler):
            def do_GET(self):
                payload = urls[self.path[1:]]
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                if self.path[1:] == release_url:
                    fixture.downloads += 1
                    if fixture.stall:
                        self.wfile.write(payload[:1000])
                        self.wfile.flush()
                        fixture.resume.wait(8)
                        return
                self.wfile.write(payload)

            def log_message(self, *_):
                pass

        source = ThreadingHTTPServer(("127.0.0.1", 0), Release)
        start_test_server(source)
        self.addCleanup(source.server_close)
        self.addCleanup(source.shutdown)
        self.addCleanup(self.resume.set)
        transport = patch("hub.distribution._open_url", side_effect=lambda url: urllib.request.urlopen(
            f"http://127.0.0.1:{source.server_port}/{url}", timeout=5))
        transport.start()
        self.addCleanup(transport.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.installer = HubInstaller(root / "data/plugin/plugin-hub/catalog", key, "u10001", root, execute_system=False)
        self.server = HubWebServer(("127.0.0.1", 0), self.installer, trusted_proxy=False)
        self.server.lan_auth.reset_password("distribution-test-password")
        start_test_server(self.server)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        _, auth, _ = json_request(urllib.request.urlopen, self.base + "/api/auth/login",
                                  {"userId": "u10001", "password": "distribution-test-password"})
        self.headers = {"X-Hub-Session": auth["sessionToken"], "X-CSRF-Token": auth["csrfToken"]}

    def api(self, path, body=None):
        status, response, _ = json_request(urllib.request.urlopen, self.base + "/api/" + path, body, headers=self.headers)
        return status, response

    def upload(self, data):
        req = urllib.request.Request(self.base + "/api/install/preview", data=data,
                                     headers={**self.headers, "Content-Type": "application/octet-stream"})
        try:
            with urllib.request.urlopen(req) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, json.load(exc)

    def wait_for(self, operation_id, predicate):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            _, op = self.api("operations?id=" + operation_id)
            if predicate(op):
                return op
            time.sleep(0.015)
        self.fail(f"Operation did not reach the expected state: {op}")

    def test_remote_catalog_cancel_stalled_download_install_uninstall_and_redownload(self):
        status, catalog = self.api("catalog")
        self.assertEqual(status, 200)
        self.assertEqual(next(p for p in catalog["catalog"]["packages"] if p["id"] == self.pkg["id"])["status"],
                         "not_installed")
        self.assertFalse(self.installer.catalog_dir.exists())
        self.stall = True
        status, pending = self.api("install", {"id": self.pkg["id"], "waitTimeoutSec": 0})
        self.assertEqual(status, 202)
        op_id = pending["operationId"]
        self.wait_for(op_id, lambda op: op["stage"] == "downloading" and (op.get("percent") or 0) > 0)
        self.assertEqual(self.api("install/cancel", {"operationId": op_id})[0], 200)
        terminal = self.wait_for(op_id, lambda op: op["operationStatus"] == "failed")
        self.assertEqual(terminal["errorCode"], "INSTALL_CANCELLED")
        self.assertEqual(list(self.server.distribution.work.iterdir()), [])
        self.assertEqual(self.installer.installed(), {})
        self.resume.set()
        self.stall = False
        for attempt in range(2):
            status, installed = self.api("install", {"id": self.pkg["id"]})
            self.assertEqual((status, installed["ok"]), (200, True), installed)
            self.assertEqual(self.installer.installed()[self.pkg["id"]], self.pkg["version"])
            self.assertEqual(self.downloads, attempt + 2)
            self.assertEqual(self.api("uninstall", {"id": self.pkg["id"]})[0], 200)
            self.assertEqual(list(self.server.distribution.work.iterdir()), [])
            self.assertFalse((self.installer.catalog_dir / "bundles").exists())

    def test_manual_signature_preview_discard_and_uncancellable_install(self):
        bad = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(self.asset)) as original, zipfile.ZipFile(bad, "w") as archive:
            archive.writestr("package.zip", original.read("package.zip"))
            archive.writestr("package.sig", b"untrusted")
        status, error = self.upload(bad.getvalue())
        self.assertEqual((status, error["errorCode"]), (400, "INVALID_PLUGIN_PACKAGE"))
        self.assertEqual(list(self.server.distribution.work.iterdir()), [])
        status, response = self.upload(self.asset)
        self.assertEqual(status, 200)
        preview = response["preview"]
        self.assertEqual((preview["id"], preview["version"], preview["name"]),
                         (self.pkg["id"], self.pkg["version"], self.pkg["name"]))
        self.assertTrue(preview["iconUrl"].startswith("data:image/png;base64,"))
        self.assertEqual(self.installer.installed(), {})
        token = {"token": preview["token"]}
        self.assertEqual(self.api("install/discard", token)[0], 200)
        self.assertEqual(self.api("install/manual", token)[0], 404)
        _, response = self.upload(self.asset)
        orig_install = self.installer.install_artifact
        entered, finish = threading.Event(), threading.Event()

        def gated_install(*args, **kwargs):
            entered.set()
            finish.wait(5)
            return orig_install(*args, **kwargs)

        with patch.object(self.installer, "install_artifact", side_effect=gated_install):
            status, op = self.api("install/manual", {"token": response["preview"]["token"], "waitTimeoutSec": 0})
            self.assertEqual(status, 202)
            self.assertTrue(entered.wait(3))
            try:
                self.assertEqual(self.api("install/cancel", {"operationId": op["operationId"]})[0], 409)
            finally:
                finish.set()
            self.wait_for(op["operationId"], lambda view: view["operationStatus"] == "succeeded")
        self.assertEqual(self.downloads, 0)
        self.assertEqual(list(self.server.distribution.work.iterdir()), [])

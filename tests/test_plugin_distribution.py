"""Installed-market HTTP flows with signed release assets and a real streaming connection."""

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from hub.developer_mode import DeveloperModeStore, main as approve_developer_mode
from hub.distribution import PluginDistribution, RAW_CATALOG
from hub.installer import HubInstaller
from hub.mirror_transport import (
    CNB_RAW_CATALOG,
    CNB_REPOSITORY_URL,
    apply_github_mirror_prefix,
    cnb_release_asset_url,
)
from hub import log_utils
from hub.server import HubWebServer
from hub.signing import ensure_signing_key, sign_detached
from hub.updater import _asset_url
from tests._helpers import FakeClock, build_sample_catalog, full_catalog_fixture, json_request, start_test_server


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
        self.urls = urls
        fixture = self

        class Release(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path[1:] not in urls:
                    self.send_error(404)
                    return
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

    def test_login_rejects_corrupt_revocation_state_and_busy_auth(self):
        from hub.security import SecurityBoundaryError
        with patch.object(self.server.revocation_store, "require_healthy", side_effect=SecurityBoundaryError("REVOCATION_STATE_CORRUPTED", "synthetic", 503)):
            self.assertEqual(self.api("auth/login", {"userId":"u10001","password":"distribution-test-password"})[0], 503)
        with patch.object(self.server.lan_auth, "authenticate_login", side_effect=SecurityBoundaryError("AUTH_BUSY", "synthetic", 429)):
            self.assertEqual(self.api("auth/login", {"userId":"u10001","password":"distribution-test-password"})[0], 429)

    def test_developer_mode_http_and_root_approval(self):
        clock = FakeClock()
        self.server.developer_mode.monotonic_clock = clock
        base = "developer-mode"
        self.assertEqual(self.api(base)[1]["developerMode"]["state"], "DISABLED")
        _, init = self.api(base + "/request/init", {})
        proof = {k: init["challenge"][k] for k in ("challengeId", "nonce", "issuedAtMs")}
        self.assertEqual(self.api(base + "/request", proof)[1]["errorCode"], "DEVELOPER_MODE_CONFIRMATION_REQUIRED")
        self.assertEqual(self.api(base + "/request/confirm", {**proof, "confirmed": True})[0], 200)
        self.assertEqual(self.api(base + "/request", proof)[1]["errorCode"], "DEVELOPER_MODE_COUNTDOWN_NOT_ELAPSED")
        clock.advance(3)
        pending = self.api(base + "/request", proof)[1]["developerMode"]
        self.assertEqual(pending["state"], "PENDING")
        code = pending["pendingCode"]
        self.assertEqual(
            pending["sshApproveCommand"],
            f"python3 /data/plugin/plugin-hub/current/hub/developer_mode.py approve --code {code}",
        )
        self.assertEqual(self.api(base + "/approve", {"code": code})[0], 404)
        for uid, supplied_code, expected in ((1000, code, 1), (0, "WRONGCODE", 1), (0, code, 0)):
            terminal = DeveloperModeStore(self.installer.security_state_dir, euid_getter=lambda: uid)
            with patch("hub.developer_mode.DeveloperModeStore", return_value=terminal), \
                    redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(approve_developer_mode(["approve", "--code", supplied_code]), expected)
            self.assertEqual(self.api(base)[1]["developerMode"]["enabled"], expected == 0)
        url, _, fingerprint = self.publish_sample_source("author", "0.1.0")
        with ThreadPoolExecutor(1) as client:
            with self.stall_metadata(url) as entered:
                adding = client.submit(self.api, "sources/add", {"url": url, "fingerprint": fingerprint})
                self.assertTrue(entered.wait(5))
                _, revoke = self.api(base + "/revoke/init", {})
                clock.advance(revoke["challenge"]["minDelaySec"])
                proof = {k: revoke["challenge"][k] for k in ("challengeId", "nonce", "issuedAtMs")}
                self.assertEqual(self.api(base + "/revoke", proof)[1]["developerMode"]["state"], "DISABLED")
            status, denied = adding.result(timeout=5)
        self.assertEqual((status, denied["errorCode"]), (403, "DEVELOPER_MODE_REQUIRED"))
        self.assertEqual([source["id"] for source in self.api("sources")[1]["sources"]], ["official"])

    def test_developer_mode_cli_parity(self):
        state_dir = self.installer.security_state_dir
        status = DeveloperModeStore(state_dir).get_status()
        self.assertEqual(status["sshRequestCommand"], "python3 /data/plugin/plugin-hub/current/hub/developer_mode.py request")
        self.assertEqual(status["sshRevokeCommand"], "python3 /data/plugin/plugin-hub/current/hub/developer_mode.py revoke")
        dev_script = Path(__import__("hub.developer_mode", fromlist=["__file__"]).__file__).resolve()
        direct = subprocess.run([sys.executable, str(dev_script), "--state-dir", str(state_dir), "status"], cwd=tempfile.gettempdir(), capture_output=True, text=True, check=False)
        self.assertEqual((direct.returncode, json.loads(direct.stdout)["developerMode"]["state"]), (0, "DISABLED"))

        def get_umask():
            cur = os.umask(0o022)
            os.umask(cur)
            return cur

        saved_umask = os.umask(0o022)
        try:
            def run_cli(argv, *, uid=0):
                out, err = io.StringIO(), io.StringIO()
                with patch("hub.developer_mode._dev_log") as log_mock, \
                        redirect_stdout(out), redirect_stderr(err):
                    rc = approve_developer_mode(argv, euid_getter=lambda: uid)
                self.assertEqual(get_umask(), 0o022)
                return rc, out.getvalue(), err.getvalue(), log_mock

            # status subcommand works for non-root and accepts --state-dir before or after subcommand
            rc, out, _, _ = run_cli(["--state-dir", str(state_dir), "status"], uid=1000)
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out)["developerMode"]["state"], "DISABLED")

            # request rejects non-root, succeeds as root, and logs persistent CLI audit event
            rc, _, err, log_mock = run_cli(["request", "--state-dir", str(state_dir)], uid=1000)
            self.assertEqual((rc, json.loads(err)["errorCode"]), (1, "ROOT_REQUIRED"))
            log_mock.assert_not_called()

            rc, out, _, log_mock = run_cli(["request", "--state-dir", str(state_dir)], uid=0)
            self.assertEqual(rc, 0)
            pending = json.loads(out)["developerMode"]
            self.assertEqual(pending["state"], "PENDING")
            code = pending["pendingCode"]
            log_mock.assert_called_once()
            self.assertEqual(log_mock.call_args.kwargs["source"], "cli")
            self.assertEqual(log_mock.call_args.kwargs["action"], "request")
            self.assertEqual(log_mock.call_args.kwargs["state"], "PENDING")
            self.assertTrue(log_mock.call_args.kwargs["persist"])

            # approve validates --ttl-hours and supports bounded expiry
            for bad_ttl in ("0", "-1", "99999"):
                rc, _, err, _ = run_cli(["approve", "--code", code, "--ttl-hours", bad_ttl, "--state-dir", str(state_dir)], uid=0)
                self.assertEqual((rc, json.loads(err)["errorCode"]), (1, "INVALID_TTL_HOURS"))
            rc, out, _, log_mock = run_cli(["--state-dir", str(state_dir), "approve", "--code", code, "--ttl-hours", "2"], uid=0)
            self.assertEqual(rc, 0)
            enabled = json.loads(out)["developerMode"]
            self.assertEqual((enabled["state"], enabled["enabledVia"]), ("ENABLED", "ssh_approve"))
            self.assertIsInstance(enabled["expiresAtMs"], int)
            self.assertAlmostEqual((enabled["expiresAtMs"] - enabled["enabledAtMs"]) / 3600000.0, 2.0, delta=0.01)
            self.assertEqual(log_mock.call_args.kwargs["action"], "approve")
            self.assertEqual(log_mock.call_args.kwargs["source"], "cli")
            self.assertTrue(log_mock.call_args.kwargs["persist"])

            # revoke rejects non-root and resets ENABLED -> DISABLED as root
            rc, _, err, log_mock = run_cli(["revoke", "--state-dir", str(state_dir)], uid=1000)
            self.assertEqual((rc, json.loads(err)["errorCode"]), (1, "ROOT_REQUIRED"))
            log_mock.assert_not_called()

            rc, out, _, log_mock = run_cli(["revoke", "--state-dir", str(state_dir)], uid=0)
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out)["developerMode"]["state"], "DISABLED")
            self.assertEqual(log_mock.call_args.kwargs["action"], "revoke")
            self.assertEqual(log_mock.call_args.kwargs["source"], "cli")
            self.assertTrue(log_mock.call_args.kwargs["persist"])
        finally:
            os.umask(saved_umask)

    def api(self, path, body=None):
        status, response, _ = json_request(urllib.request.urlopen, self.base + "/api/" + path, body, headers=self.headers)
        return status, response

    def add_trusted_source(self, url, fingerprint):
        with patch.object(DeveloperModeStore, "is_enabled", return_value=True):
            return self.api("sources/add", {"url": url, "fingerprint": fingerprint})

    @contextmanager
    def stall_metadata(self, url):
        entered, resume = threading.Event(), threading.Event()
        sources = self.server.distribution.sources
        original = sources.read_asset

        def stalled(asset_url, limit):
            if asset_url == url:
                entered.set()
                if not resume.wait(8):
                    raise TimeoutError("source stalled")
            return original(asset_url, limit)

        with patch.object(sources, "read_asset", stalled):
            try:
                yield entered
            finally:
                resume.set()

    def settled_catalog(self):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            status, response = self.api("catalog")
            self.assertEqual(status, 200, response)
            if not response["catalog"]["sourcesRefreshing"]:
                return response["catalog"]
            time.sleep(0.025)
        self.fail("catalog refresh did not finish")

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
        with self.stall_metadata(RAW_CATALOG + "/catalog.json") as entered:
            status, result = self.api("catalog")
            self.assertEqual(status, 200)
            self.assertTrue(result["catalog"]["sourcesRefreshing"])
            self.assertEqual(result["catalog"]["packages"], [])
            self.assertTrue(entered.wait(3))
        self.assertEqual(next(p for p in self.settled_catalog()["packages"] if p["id"] == self.pkg["id"])["status"],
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
        # The owner may explicitly trust a private market on a release with a different embedded author.
        publisher = patch("hub.deploy.EMBEDDED_OFFICIAL_PUBLIC_KEY_SHA256", "0" * 64)
        publisher.start()
        self.addCleanup(publisher.stop)
        _, response = self.upload(self.asset)
        self.assertEqual(response["preview"]["signatureStatus"], "thirdParty")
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
        self.settled_catalog()
        _, detail = self.api("plugin/info?id=" + self.pkg["id"])
        self.assertEqual((detail["plugin"]["signatureStatus"], detail["plugin"]["marketPackageAvailable"]),
                         ("thirdParty", True))

    def developer_package(self, signer=None, version="9.0.0", plugin_id=None, data_version=None, min_data_version=None):
        work = self.installer.root
        bundle, signature = work / "test-bundle.zip", work / "test-bundle.sig"
        with zipfile.ZipFile(io.BytesIO(self.asset)) as release:
            original = release.read("package.zip")
        with zipfile.ZipFile(io.BytesIO(original)) as source, zipfile.ZipFile(bundle, "w") as target:
            for info in source.infolist():
                contents = source.read(info)
                if info.filename == "manifest.json":
                    manifest = json.loads(contents)
                    manifest.update(name="Modified device manager", version=version)
                    if plugin_id:
                        manifest["id"] = plugin_id
                    if data_version is not None:
                        manifest["dataVersion"] = data_version
                    else:
                        manifest.pop("dataVersion", None)
                    if min_data_version is not None:
                        manifest["minDataVersion"] = min_data_version
                    else:
                        manifest.pop("minDataVersion", None)
                    contents = json.dumps(manifest).encode()
                target.writestr(info, contents)
        envelope = io.BytesIO()
        with zipfile.ZipFile(envelope, "w") as package:
            package.write(bundle, "package.zip")
            if signer:
                private, public = work / (signer + ".key"), work / (signer + ".pem")
                ensure_signing_key(private, public, create=True)
                sign_detached(bundle, private, signature)
                package.write(signature, "package.sig")
                package.write(public, "signer.pem")
        return envelope.getvalue()

    def preview_package(self, asset):
        status, result = self.upload(asset)
        self.assertEqual(status, 200, result)
        return result["preview"]

    def confirm_package(self, preview, **options):
        return self.api("install/manual", {"token": preview["token"], **options})

    def test_developer_signed_updates_and_replacement_after_uninstall(self):
        third = self.developer_package("author-a")
        self.assertEqual(self.upload(third)[1]["errorCode"], "DEVELOPER_MODE_REQUIRED")
        official = self.preview_package(self.asset)
        self.assertEqual(official["signatureStatus"], "official")
        self.assertEqual(self.confirm_package(official)[0], 200)
        # Old Hub versions only accepted the pinned release key and did not record a signer.
        state_file = self.installer.state_dir / (official["id"] + ".json")
        state = json.loads(state_file.read_bytes())
        for key in ("signatureStatus", "signerFingerprint"):
            del state[key]
        state_file.write_text(json.dumps(state), encoding="utf-8")
        with patch.object(self.server.developer_mode, "is_enabled", return_value=True) as mode:
            same = self.preview_package(self.asset)
            self.assertEqual(same["installedSignatureStatus"], "official")
            self.assertEqual(self.confirm_package(same)[0], 200)
            self.assertEqual(self.upload(third)[1]["errorCode"], "PLUGIN_SIGNER_MISMATCH")
            self.assertEqual(self.upload(self.developer_package())[1]["errorCode"], "PLUGIN_SIGNER_MISMATCH")
            conflicting = self.preview_package(self.developer_package("author-a", plugin_id="different-id"))
            self.assertEqual(self.confirm_package(conflicting)[1]["errorCode"], "PLUGIN_RESOURCE_CONFLICT")
            self.assertEqual(self.api("uninstall", {"id": official["id"]})[0], 200)
            preview = self.preview_package(third)
            self.assertEqual(preview["signatureStatus"], "thirdParty")
            self.assertNotEqual(preview["signerFingerprint"], official["signerFingerprint"])
            mode.return_value = False
            self.assertEqual(self.confirm_package(preview)[1]["errorCode"], "DEVELOPER_MODE_REQUIRED")
            mode.return_value = True
            self.assertEqual(self.confirm_package(self.preview_package(third))[0], 200)
            upgrade = self.preview_package(self.developer_package("author-a", version="9.0.1"))
            self.assertEqual(upgrade["signerFingerprint"], preview["signerFingerprint"])
            self.assertEqual(self.confirm_package(upgrade)[0], 200)
            self.assertEqual(self.upload(self.developer_package("author-b"))[1]["errorCode"], "PLUGIN_SIGNER_MISMATCH")
            self.assertEqual(self.api("install", {"id": preview["id"]})[1]["errorCode"], "PLUGIN_SIGNER_MISMATCH")
            self.assertEqual(self.installer.installed()[preview["id"]], "9.0.1")
            _, details = self.api("plugin/info?id=" + preview["id"])
            self.assertEqual(details["plugin"]["name"], "Modified device manager")
            self.assertEqual(details["plugin"]["signerFingerprint"], preview["signerFingerprint"])

    def publish_sample_source(self, repo, version, signing_key=None):
        base = f"https://raw.githubusercontent.com/example/{repo}/catalog"
        work = self.installer.root / (repo + "-" + version)
        key = signing_key or work / "keys/test-signing.pem"
        catalog, pub, fingerprint = build_sample_catalog(work, plugin_id="sample-app", version=version, signing_key=key)
        document = json.loads((catalog / "catalog.json").read_bytes())
        document["name"] = repo
        pkg = document["packages"][0]
        asset = io.BytesIO()
        with zipfile.ZipFile(asset, "w") as outer:
            outer.write(catalog / pkg["bundle"], "package.zip")
            outer.write(catalog / pkg["signature"], "package.sig")
        icon = (catalog / pkg["icon"]).read_bytes()
        pkg.update(assetName=f"sample-app-{version}.mihub", assetSize=len(asset.getvalue()),
                   releaseTag=f"plugin-sample-app-v{version}", iconSha256=hashlib.sha256(icon).hexdigest())
        (catalog / "catalog.json").write_text(json.dumps(document), encoding="utf-8")
        sign_detached(catalog / "catalog.json", key, catalog / "catalog.json.sig")
        self.urls.update({
            base + "/source-public.pem": pub.read_bytes(), base + "/icons/sample-app.png": icon,
            base + "/catalog.json": (catalog / "catalog.json").read_bytes(),
            base + "/catalog.json.sig": (catalog / "catalog.json.sig").read_bytes(),
            f"https://github.com/example/{repo}/releases/download/{pkg['releaseTag']}/{pkg['assetName']}": asset.getvalue(),
        })
        return base + "/catalog.json", key, fingerprint

    def test_source_subscription_binding_cache_and_same_id_competitor(self):
        self.assertEqual(self.api("install", {"id": "Not a package id"})[1]["errorCode"], "INVALID_PLUGIN_ID")
        url, key, fingerprint = self.publish_sample_source("author", "0.1.0")
        status, result = self.api("sources/preview", {"url": url})
        self.assertEqual(status, 200, result)
        source = result["source"]
        self.assertEqual(source["fingerprint"], fingerprint)
        status, denied = self.api("sources/add", {"url": url, "fingerprint": fingerprint})
        self.assertEqual((status, denied["errorCode"]), (403, "DEVELOPER_MODE_REQUIRED"))
        self.assertEqual(self.add_trusted_source(url, "0" * 64)[0], 409)
        with patch("hub.server.log_utils.log_event", wraps=log_utils.log_event) as logs:
            self.assertEqual(self.add_trusted_source(url, fingerprint)[0], 200)
        self.assertTrue(any(c.kwargs.get("action") == "add" and c.kwargs.get("source_id") == source["id"]
                            for c in logs.call_args_list))
        alias = url.replace("/example/author/", "/Example/Author/")
        self.assertNotEqual(alias, url)
        self.assertEqual(self.api("sources/preview", {"url": alias})[1]["errorCode"], "SOURCE_EXISTS")
        self.assertEqual(self.api("sources/enable", {"id": source["id"]})[0], 200)
        self.assertEqual(self.api("sources/remove", {"id": "official"})[0], 409)
        payload = {"id": "sample-app", "sourceId": source["id"]}
        self.assertEqual(self.api("install", payload)[0], 200)
        self.assertEqual(self.api("plugin/info?id=sample-app")[1]["plugin"]["installSource"], "author")
        self.publish_sample_source("author", "0.1.1", key)
        self.api("sources/refresh", {"id": source["id"]})
        second_url, _, second_fp = self.publish_sample_source("another", "9.0.0", key)
        second = self.api("sources/preview", {"url": second_url})[1]["source"]
        self.assertEqual(self.add_trusted_source(second_url, second_fp)[0], 200)
        def card():
            return next(p for p in self.api("catalog")[1]["catalog"]["packages"] if p["id"] == "sample-app")
        self.assertEqual((card()["sourceId"], card()["version"]), (source["id"], "0.1.1"))
        self.assertEqual(self.api("install", {**payload, "sourceId": second["id"]})[0], 409)
        self.assertEqual(self.api("install", payload)[0], 200)
        self.urls[url + ".sig"] = b"changed signature"
        self.server.distribution = PluginDistribution(self.installer, server=True)
        self.assertEqual(card()["version"], "0.1.1")
        self.settled_catalog()
        self.assertTrue(next(s for s in self.api("sources")[1]["sources"] if s["id"] == source["id"])["error"])
        self.api("sources/disable", {"id": source["id"]})
        self.assertFalse(card()["marketPackageAvailable"])
        self.assertEqual(self.api("install", {**payload, "sourceId": second["id"]})[1]["errorCode"], "PLUGIN_SOURCE_MISMATCH")
        status, denied = self.api("sources/enable", {"id": source["id"]})
        self.assertEqual((status, denied["errorCode"]), (403, "DEVELOPER_MODE_REQUIRED"))
        self.assertFalse(card()["marketPackageAvailable"])
        with patch.object(DeveloperModeStore, "is_enabled", return_value=True):
            self.assertEqual(self.api("sources/enable", {"id": source["id"]})[0], 200)
        self.api("uninstall", {"id": "sample-app"})
        self.assertIn("ID 冲突", card()["sourceIssue"])
        self.assertEqual(self.api("install", payload)[0], 409)
        self.api("sources/remove", {"id": second["id"]})
        self.assertEqual(self.api("install", payload)[0], 200)
        self.api("sources/remove", {"id": source["id"]})
        self.assertEqual((card()["installedVersion"], card()["marketPackageAvailable"]), ("0.1.1", False))

    def test_offline_source_management_while_remote_refresh_is_pending(self):
        url, _, fingerprint = self.publish_sample_source("author", "0.1.0")
        _, result = self.add_trusted_source(url, fingerprint)
        source = next(s for s in result["sources"] if s["url"] == url)
        sources = self.server.distribution.sources
        with ThreadPoolExecutor(2) as clients:
            with self.stall_metadata(url) as entered:
                refresh = clients.submit(self.api, "sources/refresh", {"id": source["id"]})
                self.assertTrue(entered.wait(5))
                _, listed = clients.submit(self.api, "sources").result(timeout=3)
                self.assertIn(source["id"], [s["id"] for s in listed["sources"]])
                _, removed = clients.submit(self.api, "sources/remove", {"id": source["id"]}).result(timeout=3)
                self.assertNotIn(source["id"], [s["id"] for s in removed["sources"]])
            self.assertEqual(refresh.result()[0], 200)
        self.assertNotIn(source["id"], sources.snapshots)
        self.assertFalse((sources.directory / (source["id"] + ".json")).exists())

    def test_cold_home_shows_signed_local_packages_until_remote_update_finishes(self):
        url, key, fingerprint = self.publish_sample_source("author", "0.1.0")
        _, added = self.add_trusted_source(url, fingerprint)
        source = next(s for s in added["sources"] if s["url"] == url)
        self.assertEqual(self.api("install", {"id": "sample-app", "sourceId": source["id"]})[0], 200)
        self.publish_sample_source("author", "0.1.1", key)

        # Boot with the release's signed first-party index and the subscribed source's disk cache.
        bundled, _, _ = full_catalog_fixture()
        self.installer.catalog_dir.mkdir(parents=True, exist_ok=True)
        for name in ("catalog.json", "catalog.json.sig"):
            shutil.copyfile(bundled / name, self.installer.catalog_dir / name)
        (self.server.distribution.sources.directory / "official.json").unlink()
        self.server.distribution = PluginDistribution(self.installer, server=True)
        with self.stall_metadata(RAW_CATALOG + "/catalog.json") as entered:
            status, response = self.api("catalog")
            self.assertEqual(status, 200)
            self.assertTrue(entered.wait(3))
            home = response["catalog"]
            self.assertTrue(home["sourcesRefreshing"])
            cards = {p["id"]: p for p in home["packages"]}
            self.assertEqual(cards[self.pkg["id"]]["version"], self.pkg["version"])
            cached = cards["sample-app"]
            self.assertEqual((cached["installedVersion"], cached["version"], cached["marketPackageAvailable"]),
                             ("0.1.0", "0.1.0", True))
        offered = next(p for p in self.settled_catalog()["packages"] if p["id"] == "sample-app")
        self.assertEqual((offered["installedVersion"], offered["version"]), ("0.1.0", "0.1.1"))

    def test_install_and_remove_a_plugin_outside_the_market(self):
        catalog, key, fingerprint = build_sample_catalog(self.installer.root / "third-party", plugin_id="sample-app")
        package = json.loads((catalog / "catalog.json").read_bytes())["packages"][0]
        envelope = io.BytesIO()
        with zipfile.ZipFile(envelope, "w") as archive:
            archive.write(catalog / package["bundle"], "package.zip")
            archive.write(catalog / package["signature"], "package.sig")
            archive.write(key, "signer.pem")
        with patch.object(self.server.developer_mode, "is_enabled", return_value=True):
            preview = self.preview_package(envelope.getvalue())
            self.assertEqual(self.confirm_package(preview)[0], 200)
        _, market = self.api("catalog")
        card = next(row for row in market["catalog"]["packages"] if row["id"] == "sample-app")
        self.assertEqual((card["status"], card["signatureStatus"]), ("installed", "thirdParty"))
        _, details = self.api("plugin/info?id=sample-app")
        self.assertEqual(details["plugin"]["signerFingerprint"], fingerprint)
        icon = urllib.request.Request(self.base + "/catalog/" + card["icon"], headers=self.headers)
        with urllib.request.urlopen(icon) as response:
            self.assertEqual(response.read(), (catalog / package["icon"]).read_bytes())
        self.assertEqual(self.api("uninstall", {"id": "sample-app"})[0], 200)
        self.assertEqual(self.api("plugin/info?id=sample-app")[0], 404)

    def test_unsigned_install_and_explicit_confirmation_for_overwrite(self):
        unsigned = self.developer_package()
        self.assertEqual(self.upload(unsigned)[1]["errorCode"], "DEVELOPER_MODE_REQUIRED")
        with patch.object(self.server.developer_mode, "is_enabled", return_value=True):
            invalid = io.BytesIO()
            with zipfile.ZipFile(io.BytesIO(unsigned)) as package, zipfile.ZipFile(invalid, "w") as target:
                target.writestr("package.zip", package.read("package.zip"))
                target.writestr("package.sig", b"invalid")
            self.assertEqual(self.upload(invalid.getvalue())[1]["errorCode"], "INVALID_PLUGIN_PACKAGE")
            first = self.preview_package(unsigned)
            stale = self.preview_package(unsigned)
            self.assertEqual((first["signatureStatus"], first["installedSignatureStatus"], first["signerFingerprint"]),
                             ("unsigned", None, None))
            self.assertEqual(self.confirm_package(first)[0], 200)
            denied = self.confirm_package(stale, confirmUnsignedOverwrite=True)
            self.assertEqual((denied[0], denied[1]["errorCode"]), (409, "UNSIGNED_OVERWRITE_CONFIRM_REQUIRED"))
            reinstall = self.preview_package(unsigned)
            self.assertEqual(reinstall["installedSignatureStatus"], "unsigned")
            self.assertEqual(self.confirm_package(reinstall)[1]["errorCode"], "UNSIGNED_OVERWRITE_CONFIRM_REQUIRED")
            self.assertEqual(self.confirm_package(self.preview_package(unsigned), confirmUnsignedOverwrite=True)[0], 200)
            later = self.preview_package(self.developer_package(version="9.0.2"))
            upgrade = self.preview_package(self.developer_package(version="9.0.1"))
            self.assertEqual(self.confirm_package(upgrade, confirmUnsignedOverwrite=True)[0], 200)
            self.assertEqual(self.confirm_package(later, confirmUnsignedOverwrite=True)[1]["errorCode"],
                             "UNSIGNED_OVERWRITE_CONFIRM_REQUIRED")
            self.assertEqual(self.upload(self.asset)[1]["errorCode"], "PLUGIN_SIGNER_MISMATCH")

    def test_manual_data_version_preview_downgrade_force_and_clean_data_http_flows(self):
        with patch.object(self.server.developer_mode, "is_enabled", return_value=True) as dev_mode:
            key = self.installer.root / "ext-author.key"
            # 1. Install v2.0.0 (dataVersion=2, minDataVersion=1) with residual state on disk
            pkg_v2 = self.developer_package("ext-author", version="2.0.0", plugin_id="ext-demo", data_version=2, min_data_version=1)
            prev_v2 = self.preview_package(pkg_v2)
            self.assertEqual((prev_v2["dataVersion"], prev_v2["minDataVersion"], prev_v2["compatibility"]["status"]),
                             (2, 1, "compatible"))
            self.assertEqual(self.confirm_package(prev_v2)[0], 200)
            state_dir = self.installer.root / "data/backup/plugins/ext-demo/state"
            state_dir.mkdir(parents=True, exist_ok=True)
            (state_dir / "settings.json").write_text('{"v":2}', encoding="utf-8")

            # 2. Preview v1.9.0 (dataVersion=2) -> compatible_downgrade, one-step install succeeds preserving data
            pkg_v19 = self.developer_package("ext-author", version="1.9.0", plugin_id="ext-demo", data_version=2, min_data_version=1)
            prev_v19 = self.preview_package(pkg_v19)
            self.assertEqual((prev_v19["compatibility"]["status"], prev_v19["compatibility"]["isDowngrade"]),
                             ("compatible_downgrade", True))
            self.assertEqual(self.confirm_package(prev_v19)[0], 200)
            self.assertEqual(self.installer.installed()["ext-demo"], "1.9.0")
            self.assertEqual((state_dir / "settings.json").read_text(encoding="utf-8"), '{"v":2}')

            # 3. Preview v1.0.0 (dataVersion=1) -> incompatible_data_newer (HTTP 200 preview, 409 on raw confirm)
            pkg_v1 = self.developer_package("ext-author", version="1.0.0", plugin_id="ext-demo", data_version=1)
            prev_v1 = self.preview_package(pkg_v1)
            self.assertEqual(prev_v1["compatibility"]["status"], "incompatible_data_newer")
            self.assertEqual(prev_v1["compatibility"]["requiredCleanMode"], "config")
            self.assertEqual(self.confirm_package(prev_v1)[1]["errorCode"], "PLUGIN_DATA_INCOMPATIBLE")

            # 4. Developer-mode confirmDataIncompatible=True: 403 when disabled, 200 when enabled (keeps high watermark 2)
            prev_v1_b = self.preview_package(pkg_v1)
            dev_mode.return_value = False
            self.assertEqual(self.confirm_package(prev_v1_b, confirmDataIncompatible=True)[1]["errorCode"], "DEVELOPER_MODE_REQUIRED")
            dev_mode.return_value = True
            self.assertEqual(self.confirm_package(prev_v1_b, confirmDataIncompatible=True)[0], 200)
            self.assertEqual(self.installer.plugin_info("ext-demo")["storedDataVersion"], 2)

            # 5. Clean-and-install via manual install requires confirmClean=True
            prev_v1_c = self.preview_package(pkg_v1)
            self.assertEqual(self.confirm_package(prev_v1_c, cleanMode="config")[1]["errorCode"], "CLEAN_CONFIRM_REQUIRED")
            self.assertEqual(self.confirm_package(prev_v1_c, cleanMode="config", confirmClean=True)[0], 200)
            self.assertFalse((state_dir / "settings.json").exists())
            self.assertEqual(self.installer.plugin_info("ext-demo")["storedDataVersion"], 1)

            # 6. /api/plugin/clean-data rejects installed plugins, cleans uninstalled retained data & serves retained icon
            self.assertEqual(
                self.api("plugin/clean-data", {"id": "ext-demo", "cleanMode": "config", "confirmClean": True})[1]["errorCode"],
                "PLUGIN_INSTALLED",
            )
            state_dir.mkdir(parents=True, exist_ok=True)
            (state_dir / "saved.json").write_text("{}", encoding="utf-8")
            self.assertEqual(self.api("uninstall", {"id": "ext-demo"})[0], 200)
            _, cat = self.api("catalog")
            retained_card = next(p for p in cat["catalog"]["packages"] if p["id"] == "ext-demo")
            self.assertTrue(retained_card["retainedOnly"])
            self.assertTrue(retained_card["residualData"]["present"])
            icon_req = urllib.request.Request(self.base + "/catalog/" + retained_card["icon"], headers=self.headers)
            with urllib.request.urlopen(icon_req) as icon_resp:
                self.assertEqual(icon_resp.status, 200)

            self.assertEqual(
                self.api("plugin/clean-data", {"id": "ext-demo", "cleanMode": "config"})[1]["errorCode"],
                "CLEAN_CONFIRM_REQUIRED",
            )
            st_clean, clean_res = self.api("plugin/clean-data", {"id": "ext-demo", "cleanMode": "config", "confirmClean": True})
            self.assertEqual((st_clean, clean_res["ok"], clean_res["residualData"]["present"]), (200, True, False))
            self.assertFalse(any(p["id"] == "ext-demo" for p in self.api("catalog")[1]["catalog"]["packages"]))
            try:
                urllib.request.urlopen(icon_req)
                self.fail("Expected 404 after retained icon cleanup")
            except urllib.error.HTTPError as exc:
                self.assertEqual(exc.code, 404)
                exc.close()

    def test_candidate_signature_is_checked_before_mirror_acceptance_and_catalog_reads_continue(self):
        import io
        import zipfile
        from hub.mirror_transport import cnb_release_asset_url
        from hub import distribution as dist_mod
        import concurrent.futures
        # A damaged signature from an otherwise correct envelope should fall back
        # to another source. All files are signed synthetic fixture artifacts.
        original=io.BytesIO(self.asset)
        changed=io.BytesIO()
        with zipfile.ZipFile(original) as src, zipfile.ZipFile(changed,"w") as dst:
            for info in src.infolist():
                content=src.read(info)
                if info.filename=="package.sig":
                    # Keep the exact member length but produce an invalid signature.
                    content=bytes(len(content))
                dst.writestr(info,content)
        diff=len(self.asset)-len(changed.getvalue())
        self.assertGreaterEqual(diff,0)
        with zipfile.ZipFile(changed,"a") as dst:
            dst.comment=b"X"*diff
        self.assertEqual(len(changed.getvalue()),len(self.asset))
        cnb=cnb_release_asset_url(self.pkg["releaseTag"],self.pkg["assetName"])
        self.urls[cnb]=changed.getvalue()
        github=_asset_url(self.pkg["releaseTag"],self.pkg["assetName"])
        seen=[]
        base_open=dist_mod._open_url
        def delayed(url):
            seen.append(url)
            if url==github:
                time.sleep(0.12)
            return base_open(url)
        dist=self.server.distribution
        # Hold the actual install callback and verify that catalog cache reads
        # can finish while source mutation remains serialized.
        entered=threading.Event()
        resume=threading.Event()
        install=self.installer.install_artifact
        def slow_install(*args,**kwargs):
            entered.set()
            self.assertTrue(resume.wait(5))
            return install(*args,**kwargs)
        details=[]
        with patch.object(dist_mod,"_open_url",side_effect=delayed),patch.object(self.installer,"install_artifact",side_effect=slow_install),concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
            future=executor.submit(dist.install_online,self.pkg["id"],progress=lambda _op,**kw:details.append(kw.get("detail","")))
            try:
                self.assertTrue(entered.wait(5))
                self.assertTrue(dist.sources.state_lock.acquire(timeout=0.5))
                dist.sources.state_lock.release()
                self.assertFalse(dist.sources.mutation_lock.acquire(blocking=False))
                self.assertTrue(executor.submit(dist.catalog,cached=True).result(timeout=2)[0]["packages"])
            finally:
                resume.set()
            self.assertEqual(future.result(timeout=10)["id"],self.pkg["id"])
        self.assertIn(cnb,seen)
        self.assertIn(github,seen)
        self.assertTrue(any("GitHub" in detail for detail in details))

    def test_official_source_auto_selects_fast_cnb_and_dynamic_proxies_with_fallback(self):
        # Populate CNB URLs for the official catalog, icon, and devicemanager .mihub asset.
        cnb_release_url = cnb_release_asset_url(self.pkg["releaseTag"], self.pkg["assetName"])
        github_release_url = _asset_url(self.pkg["releaseTag"], self.pkg["assetName"])
        proxy_release_url = apply_github_mirror_prefix("https://ghfast.top", github_release_url)
        self.urls[f"{CNB_RAW_CATALOG}/catalog.json"] = self.urls[f"{RAW_CATALOG}/catalog.json"]
        self.urls[f"{CNB_RAW_CATALOG}/catalog.json.sig"] = self.urls[f"{RAW_CATALOG}/catalog.json.sig"]
        self.urls[f"{CNB_RAW_CATALOG}/{self.pkg['icon']}"] = self.urls[f"{RAW_CATALOG}/{self.pkg['icon']}"]
        self.urls[cnb_release_url] = self.asset

        # 1. Slow GitHub vs fast CNB: catalog, icon, and .mihub download automatically pick CNB.
        github_hold = threading.Event()
        seen_urls = []
        import hub.distribution as dist_mod
        base_open = dist_mod._open_url
        with patch.object(dist_mod, "_open_url", side_effect=lambda url: (
            seen_urls.append(url),
            github_hold.wait(0.8) if url in (github_release_url, f"{RAW_CATALOG}/{self.pkg['icon']}", f"{RAW_CATALOG}/catalog.json") else None,
            base_open(url),
        )[-1]):
            try:
                catalog, err = self.server.distribution.catalog()
                self.assertIsNone(err)
                self.assertIn("githubMirrors", catalog)
                self.assertTrue(any(p["id"] == self.pkg["id"] for p in catalog["packages"]))
                icon_bytes = self.server.distribution.icon(f"{self.pkg['id']}.png")
                self.assertIsNotNone(icon_bytes)
                progress_details = []
                res = self.server.distribution.install_online(
                    self.pkg["id"],
                    operation_id="op-auto-cnb",
                    progress=lambda _op, **kw: progress_details.append(kw.get("detail")) if kw.get("detail") else None,
                )
                self.assertEqual(res["id"], self.pkg["id"])
                self.assertIn("正在从 CNB 下载安装包", progress_details)
                self.assertIn(cnb_release_url, seen_urls)
            finally:
                github_hold.set()

        # 2. If CNB serves corrupted bytes matching length and ghfast.top proxy is fast, pick proxy.
        self.assertEqual(self.api("uninstall", {"id": self.pkg["id"]})[0], 200)
        self.urls[cnb_release_url] = b"PK\x03\x04" + b"\x00" * (len(self.asset) - 4)
        self.urls[proxy_release_url] = self.asset
        proxy_hold = threading.Event()
        proxy_details = []
        with patch.object(dist_mod, "_open_url", side_effect=lambda url: (
            proxy_hold.wait(0.8) if url == github_release_url else None,
            base_open(url),
        )[-1]):
            try:
                res_proxy = self.server.distribution.install_online(
                    self.pkg["id"],
                    operation_id="op-auto-proxy",
                    progress=lambda _op, **kw: proxy_details.append(kw.get("detail")) if kw.get("detail") else None,
                )
            finally:
                proxy_hold.set()
        self.assertEqual(res_proxy["id"], self.pkg["id"])
        self.assertTrue(any("ghfast.top" in d for d in proxy_details), proxy_details)

        # 3. If both CNB and proxy serve corrupted bytes matching length, install_online falls back to GitHub seamlessly.
        self.assertEqual(self.api("uninstall", {"id": self.pkg["id"]})[0], 200)
        self.urls[proxy_release_url] = b"PK\x03\x04" + b"\x00" * (len(self.asset) - 4)
        fallback_details = []
        res_fb = self.server.distribution.install_online(
            self.pkg["id"],
            operation_id="op-fallback-github",
            progress=lambda _op, **kw: fallback_details.append(kw.get("detail")) if kw.get("detail") else None,
        )
        self.assertEqual(res_fb["id"], self.pkg["id"])
        self.assertTrue(any("已切换至 GitHub" in d or "GitHub" in d for d in fallback_details), fallback_details)

        # 4. Third-party subscribed source must only query its own URL, never CNB or public GitHub proxies.
        third_url, _, third_fp = self.publish_sample_source("third", "0.1.0")
        with patch.object(DeveloperModeStore, "is_enabled", return_value=True):
            _, added = self.api("sources/add", {"url": third_url, "fingerprint": third_fp})
        third_id = next(s["id"] for s in added["sources"] if s["url"] == third_url)
        seen_third = []
        with patch.object(dist_mod, "_open_url", side_effect=lambda url: (seen_third.append(url), base_open(url))[-1]):
            res_third = self.server.distribution.install_online("sample-app", source_id=third_id)
        self.assertEqual(res_third["id"], "sample-app")
        self.assertTrue(all("cnb.cool" not in u and "ghfast.top" not in u and "gh-proxy.org" not in u for u in seen_third), seen_third)

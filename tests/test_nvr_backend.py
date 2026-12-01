"""HTTP control, parent-session revocation and media resource authorization."""

from contextlib import closing
import http.client
import json
from pathlib import Path
import re
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from hub.security import DataPoolSandbox
from hub.nvr_transport import revoke_native_media
from hub.services.nvr_service import ManagedNvrEngine, NvrHTTPServer, NvrMedia


class NvrGatewayTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        sandbox = DataPoolSandbox(root / "pool", "u10001", require_ready=True)
        sandbox.data_root.mkdir(parents=True)
        engine = ManagedNvrEngine(root / "state", sandbox, root / "unused-binary")
        media = NvrMedia(engine, sandbox)
        self.addCleanup(engine.close)
        self.addCleanup(media.close)
        self.installed = root / "nvr.json"
        self.state = {"managed": True, "userId": "u10001", "nativeProjected": True,
                      "manifest": {"id": "nvr", "firstPartySocketBridge": True}}
        self.installed.write_text(json.dumps(self.state))
        self.public = "/plugin/10001/xmhubnvr"
        self.control = "/plugin/u10001/nvr"
        self.server = NvrHTTPServer(("127.0.0.1", 0), engine=engine, media=media,
                                    install_state=self.installed, trusted_proxy=True, cgi_proxy_token="fixture-gateway",
                                    ui_dir=Path(__file__).resolve().parents[1] / "adapters/nvr/ui")
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.proxy = {"X-Xiaomi-Proxy-Token": "fixture-gateway", "X-Xiaomi-Authenticated-User": "u10001",
                      "X-Xiaomi-Nvr-Entry": "projection", "X-Xiaomi-Nvr-Prefix": self.public}
        status, html, headers = self.request("GET", self.control + "/", self.proxy)
        self.assertEqual(status, 200)
        self.assertIn("media-src 'self' blob:", headers["Content-Security-Policy"])
        self.headers = {**self.proxy, "X-Nvr-Session": re.search(rb'name="session-token" content="([^"]+)', html)[1].decode(),
                        "X-CSRF-Token": re.search(rb'name="csrf-token" content="([^"]+)', html)[1].decode()}
        self.sandbox = sandbox
        self.db = engine.state_dir / "nvr.db"

    def request(self, method, path, headers=None, body=None):
        conn = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        try:
            conn.request(method, path, headers=headers or {}, body=None if body is None else json.dumps(body))
            response = conn.getresponse()
            return response.status, response.read(), dict(response.getheaders())
        finally:
            conn.close()

    def post(self, path, body):
        status, data, headers = self.request("POST", self.control + path, self.headers, body)
        self.assertEqual(status, 200, data)
        return json.loads(data), headers

    def test_control_to_range_and_media_grant_lifecycle(self):
        logical = self.sandbox.default_logical_root
        folder, _ = self.post("/api/storage/dirs", {"parent": logical, "name": "NVR"})
        self.assertIn(folder["path"], folder["directories"])
        self.post("/api/storage/config", {"recordingDir": folder["path"], "retentionDays": 10,
                                          "diskThresholdPercent": 85})
        # Offline source. Failure to find ffprobe still permits a saved camera.
        with patch("hub.services.nvr_engine.FFPROBE", str(self.db.parent / "missing-probe")):
            camera, _ = self.post("/api/cameras/save", {"name": "Fixture", "mainUrl": "rtsp://192.0.2.2/main",
                                                         "mainUsername": "fixture", "mainPassword": "probe-private"})
        cam = camera["camera"]["id"]
        status, state, _ = self.request("GET", self.control + "/api/state", self.headers)
        self.assertEqual(status, 200)
        self.assertNotIn(b"probe-private", state)
        self.assertEqual(json.loads(state)["capabilities"]["mediaBasePath"], self.public + "/media/")
        sample = self.sandbox.data_root / "NVR" / cam / "fixture.mp4"
        sample.parent.mkdir()
        sample.write_bytes(b"playback-fixture")
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("CREATE TABLE recordings(id,camera_id,file_path,format,started_at,ended_at,duration,file_size)")
            db.execute("INSERT INTO recordings VALUES(?,?,?,?,?,?,?,?)",
                       ("rec", cam, str(sample), "h264", "2026-10-01 01:00:00", "2026-10-01 01:00:08",
                        8, sample.stat().st_size))
        download, _ = self.post("/api/recordings/prepare-download", {"recordingId": "rec", "mode": "original"})
        self.assertEqual(download["fileServicePath"], f"/pool0/data/NVR/{cam}/fixture.mp4")
        request_headers = {**self.headers, "X-CSRF-Token": ""}
        self.assertEqual(self.request("POST", self.control + "/api/media/session", request_headers, {})[0], 403)
        grant, headers = self.post("/api/media/session", {})
        cookie = headers["Set-Cookie"].split(";", 1)[0]
        for attr in ("HttpOnly", "Secure", "SameSite=None", "Partitioned", "Max-Age=600",
                     "Path=" + grant["mediaBasePath"]):
            self.assertIn(attr, headers["Set-Cookie"])
        url = self.public + "/media/recordings/rec/file"
        self.assertEqual(self.request("GET", url)[0], 403)
        self.assertEqual(self.request("GET", url, {"Cookie": cookie + "x"})[0], 403)
        self.assertEqual(self.request("GET", url.replace("xmhubnvr", "pluginhub/apps/nvr"), {"Cookie": cookie})[0], 403)
        self.assertEqual(self.request("GET", url.replace("10001", "10002"), {"Cookie": cookie})[0], 403)
        now = int(time.time())
        fields = cookie.split("=", 1)[1].split(".")
        for start, end in ((now-62, now-2), (now, now+901)):
            body = ".".join([str(start), str(end), *fields[2:-1]])
            oversized = "xiaomi_nvr_media_session=" + body + "." + self.server.media_signature(body)
            self.assertEqual(self.request("GET", url, {"Cookie": oversized})[0], 403)
        self.assertEqual(self.request("HEAD", url, {"Cookie": cookie})[:2], (200, b""))
        status, data, headers = self.request("GET", url, {"Cookie": cookie, "Range": "bytes=1-4"})
        self.assertEqual((status, data, headers["Content-Range"]), (206, b"layb", "bytes 1-4/16"))
        self.assertEqual(self.request("GET", url, {"Cookie": cookie, "Range": "bytes=90-"})[0], 416)
        self.installed.write_text(json.dumps({**self.state, "nativeProjected": False}))
        self.assertEqual(self.request("GET", url, {"Cookie": cookie})[0], 403)
        self.installed.write_text(json.dumps({**self.state, "nvrProjectionEpoch": "next"}))
        self.assertEqual(self.request("GET", url, {"Cookie": cookie})[0], 403)
        _, headers = self.post("/api/media/session", {})
        fresh = {"Cookie": headers["Set-Cookie"].split(";", 1)[0]}
        self.assertEqual(self.request("GET", url, fresh)[0], 200)
        revoke_native_media(self.installed)
        self.assertEqual(self.request("GET", url, fresh)[0], 403)
        _, headers = self.post("/api/media/session", {})
        fresh = {"Cookie": headers["Set-Cookie"].split(";", 1)[0]}
        self.installed.unlink()
        self.assertEqual(self.request("GET", url, fresh)[0], 403)
        self.installed.write_text(json.dumps({**self.state, "nvrProjectionEpoch": "next"}))
        self.post("/api/auth/logout", {})
        self.assertEqual(self.request("GET", url, fresh)[0], 403)
